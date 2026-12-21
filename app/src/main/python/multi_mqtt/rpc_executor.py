"""与传输层无关的 Python RPC 执行器。"""

import ast
import asyncio
import builtins
import collections
import contextlib
import ctypes
import io
import queue
import sys
import threading
import textwrap
import time
import traceback


# ------------------------------------------------------------------ #
# code alias 指令关键字
# ------------------------------------------------------------------ #
# 关键字本身定义为 list：运行期可动态增删元素来自定义触发词。例如
# ``rpc_executor.ALIAS_KEYWORDS.append('a')`` 之后 ``#a abc`` 与
# ``#alias abc`` 等价；增删查改所有指令都从同一个 list 匹配。
# 两个 list 不应包含相同元素（重叠时按 alias 语义解析）。
ALIAS_KEYWORDS = ["alias",'a']
UNALIAS_KEYWORDS = ["unalias",'ua','d']
#发送只有 #alias 三个字（不带名字、不带代码）即可 list all alias


# 别名带参数调用：``<别名>=<参数>``（如 ``git_pull=/home/u/dir``）。参数按
# 字符串原样写进 ALIAS_ARG_NAME，别名 body 用 ``_alias_arg`` 读；空参数是
# 空串，body 自己兜底（``dir = _alias_arg or '/默认/路径'``）。
ALIAS_ARG_SEP = "="
ALIAS_ARG_NAME = "_alias_arg"
# 前缀别名：``#alias git+`` 注册后，输入 ``git status`` 命中，前缀之后剩余
# 的 ``status`` 写进 ALIAS_ARG_NAME。有效前缀（去掉末尾 +）最少这么长，
# 避免 ``a+`` 这类单字符前缀劫持所有以该字符开头的输入。
ALIAS_PREFIX_SUFFIX = "+"
ALIAS_PREFIX_MIN_LEN = 2
# 输入首字符是 ``\`` 时剥掉并**完全跳过**别名展开（三种模式都不匹配），
# 原样作为 Python 代码执行。
ALIAS_ESCAPE = "\\"
# 未知参数默认严格报错（C2）；置 True 改为忽略并在返回 dict 里写 warnings。
ALIAS_PARAMS_LENIENT = False
# 预留：完整正则别名。v1 规范只承诺前缀语义，默认永不开启。
ALIAS_REGEX = False

# body 顶层自由变量里的内置名不算「可绑定参数」：它们不属于调用方数据，
# 也不该被必填校验（print/open 等永远从内置命名空间解析）。
_BUILTIN_NAMES = frozenset(dir(builtins))

# 执行线程池：旧实现每次 execute 都新建一个线程（排队等锁的请求也照样建），
# 线程创建/销毁既浪费调度，又会让 glibc 为每个新线程扩散 arena、放大堆碎片。
# 改为固定数量的 daemon 工作线程 + 有界待办队列：
# - 执行串行性仍由 PythonExecutor.lock 保证，语义不变；
# - 队列满时拒绝新请求（明确 busy 错误），不再无界堆线程。
EXEC_POOL_WORKERS = 4
EXEC_POOL_MAX_PENDING = 128

# [忙判定] execute_async 排队等锁的宽限秒数：超过这个时间仍拿不到执行权，
# 说明上一个请求还在跑，此时立刻回 ``busy`` 错误并**作废本次请求**（绝不
# 晚到执行），而不是让客户端一直干等到自己的 timeout。异步通道客户端超时
# 通常只有几十秒，而 rpc_exec_timeout 默认 999s，没有这道判定时"设备正忙"
# 只能表现为"完全超时"。0 = 关闭忙判定（恢复旧行为：一直排队到拿到锁）。
RPC_BUSY_GRACE = 1.0

# RPC 执行期 stdout 捕获上限（字符数）。``io.StringIO`` 本身无上限，
# 一句 ``while True: print(...)`` 就能在 #interrupt / 超时生效之前把进程
# 内存打爆；超过上限后只保留前 RPC_STDOUT_MAX_CHARS 个字符，后续输出丢弃
# 并在结尾标注截断（print 本身不报错，用户代码行为不变）。
RPC_STDOUT_MAX_CHARS = 1_000_000


class _BoundedDaemonPool:
    def __init__(self, workers=EXEC_POOL_WORKERS,
                 max_pending=EXEC_POOL_MAX_PENDING, name="rpc-exec"):
        self._q = queue.Queue(maxsize=max(1, int(max_pending)))
        for _i in range(max(1, int(workers))):
            threading.Thread(target=self._loop,
                             name="%s-%d" % (name, _i),
                             daemon=True).start()

    def _loop(self):
        while True:
            job = self._q.get()
            try:
                job()
            except BaseException:      # job 自带兜底，这里防线程意外退出
                traceback.print_exc()

    def submit(self, job) -> bool:
        try:
            self._q.put_nowait(job)
            return True
        except queue.Full:
            return False


_EXEC_POOL = None
_EXEC_POOL_LOCK = threading.Lock()


def _get_exec_pool() -> _BoundedDaemonPool:
    global _EXEC_POOL
    if _EXEC_POOL is None:
        with _EXEC_POOL_LOCK:
            if _EXEC_POOL is None:
                _EXEC_POOL = _BoundedDaemonPool()
    return _EXEC_POOL


class AliasSpecError(ValueError):
    """别名注册期规格错误（R1–R6），调用方据此拒绝注册。"""


def scan_string_literal(text, start=0):
    """扫描 ``text[start:]`` 开头的 Python 字符串字面量，返回 ``(值, 结束下标)``。

    只支持单行、无前缀的 ``'...'`` / ``"..."``（``ast.literal_eval`` 语义，
    因此 ``\\n`` / ``\\t`` / ``\\"`` / ``\\\\`` / ``\\xNN`` 等转义都按 Python
    规则解码）。引号未闭合、转义非法或求值结果不是 ``str`` 时抛
    :class:`AliasSpecError`，调用方据此拒绝注册。
    """
    if not isinstance(text, str) or start < 0 or start >= len(text):
        raise AliasSpecError('alias error: 缺少字符串字面量')
    quote = text[start]
    if quote not in '"\'':
        raise AliasSpecError(
            'alias error: 名字的字符串字面量必须以引号开头: %r' % text[start:])
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == '\\':
            index += 2
            continue
        if char == quote:
            literal = text[start:index + 1]
            try:
                value = ast.literal_eval(literal)
            except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
                raise AliasSpecError(
                    'alias error: 名字不是合法的字符串字面量: %r' % literal)
            if not isinstance(value, str):
                raise AliasSpecError(
                    'alias error: 名字的字符串字面量必须求值为 str: %r' % literal)
            return value, index + 1
        index += 1
    raise AliasSpecError(
        'alias error: 字符串名字的引号未闭合: %r' % text[start:])


def split_string_literal(text):
    """拆出开头的字符串字面量，返回 ``(解码值, 字面量之后的剩余原文)``。"""
    value, end = scan_string_literal(text, 0)
    return value, text[end:]


def split_alias_call(code):
    """把 ``<别名>=<参数>`` 拆成 ``(别名, 参数)``；不是该形态返回 None。

    只用**第一个** ``=`` 作分隔符，因此参数里可以继续出现 ``=`` 和 ``/``
    （路径、查询串都原样保留，不做 strip / 解码以外的处理）。

    名字含空白时不能裸写（``a b=1`` 仍返回 None），必须用字符串字面量：
    ``"a b"=/x``、``'a b'=/x``；字面量之后必须紧跟 ``=``。
    """
    if not isinstance(code, str):
        return None
    text = code.strip()
    if not text:
        return None
    if text[0] in '"\'':
        try:
            name, rest = split_string_literal(text)
        except AliasSpecError:
            return None
        if not rest.startswith(ALIAS_ARG_SEP):
            return None
        if not is_valid_alias_name(name):
            return None
        return name, rest[len(ALIAS_ARG_SEP):]
    name, sep, arg = text.partition(ALIAS_ARG_SEP)
    name = name.strip()
    if not sep or not name or any(ch.isspace() for ch in name):
        return None
    return name, arg


def split_alias_names(text):
    """按空白切分 ``#unalias`` 的名字列表，但把字符串字面量当作一个整体。

    ``#unalias "a b" c`` → ``['a b', 'c']``；字面量里的空格不会被折叠，
    引号未闭合时抛 :class:`AliasSpecError`。裸名字不含空白，因此与旧的
    ``str.split()`` 行为完全一致。
    """
    if not isinstance(text, str):
        return []
    names = []
    index, size = 0, len(text)
    while index < size:
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if char in '"\'':
            name, index = scan_string_literal(text, index)
            names.append(name)
            continue
        start = index
        while index < size and not text[index].isspace():
            index += 1
        names.append(text[start:index])
    return names


def quote_alias_name(name):
    """把解码后的名字渲染成**可粘贴回指令行**的形式。

    能裸写（无空白、不以引号开头、不会被误解析成 prefix / 签名形态）时
    原样返回；否则用 ``repr()`` 加引号与转义（``repr('a b')`` →
    ``'a b'``），保证 ``#alias <列表输出>`` 能再次注册出同一个名字。
    """
    if isinstance(name, str) and name \
            and not any(ch.isspace() for ch in name) \
            and name[0] not in '"\'':
        try:
            spec = parse_alias_signature(name)
        except AliasSpecError:
            spec = None
        if spec is not None and spec['name'] == name \
                and spec['mode'] == 'plain':
            return name
    return repr(name)


def is_valid_alias_name(name):
    """别名名字是否可注册并长期保存（#alias 与 rpc.json 共用同一套规则）。

    名字不再限制为 Python 标识符：``ime.apk``、``v1.2``、中文等都可以，
    因为别名替换只做整段精确匹配 + ``<名字>=<参数>`` 前缀匹配 + 前缀模式，
    不走 Python 标识符解析。

    裸名字（``#alias a b``）仍不允许空白（保留“一行一个名字”的既有语义）；
    需要空白/引号/换行等字符时，指令行里写成 Python 字符串字面量
    （``#alias "a b"``），解码后即可保存。这里校验的是**解码后的名字**：

    * 非空；
    * 首尾不能有空白（指令行与 URL 会 strip，否则永远匹配不上）；
    * 允许内部空白（空格、制表符、``\\n`` 等，来自显式字面量）；
    * 其它控制字符（NUL、DEL 等）仍拒绝，避免 URL / JSON / 终端歧义。
    """
    if not isinstance(name, str) or not name:
        return False
    if name != name.strip():
        return False
    return not any(
        (ord(ch) < 32 and not ch.isspace()) or ord(ch) == 127
        for ch in name)


# ------------------------------------------------------------------ #
# 别名注册规格解析（名字 / params 签名 / 前缀）与自由变量计算
# ------------------------------------------------------------------ #

def _split_top_level(text, separator=','):
    """按顶层分隔符切分，忽略字符串字面量与括号内部的分隔符。"""
    parts, buffer = [], []
    depth = 0
    quote = None
    index, size = 0, len(text)
    while index < size:
        char = text[index]
        if quote is not None:
            buffer.append(char)
            if char == '\\' and index + 1 < size:
                buffer.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in '"\'':
            quote = char
            buffer.append(char)
        elif char in '([{':
            depth += 1
            buffer.append(char)
        elif char in ')]}':
            depth -= 1
            buffer.append(char)
        elif char == separator and depth == 0:
            parts.append(''.join(buffer))
            buffer = []
        else:
            buffer.append(char)
        index += 1
    parts.append(''.join(buffer))
    return parts


def _partition_top_level(text, separator='='):
    """在顶层第一个分隔符处切开，返回 ``(左, 右, 是否找到)``。"""
    depth = 0
    quote = None
    index, size = 0, len(text)
    while index < size:
        char = text[index]
        if quote is not None:
            if char == '\\' and index + 1 < size:
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in '"\'':
            quote = char
        elif char in '([{':
            depth += 1
        elif char in ')]}':
            depth -= 1
        elif char == separator and depth == 0:
            return text[:index], text[index + 1:], True
        index += 1
    return text, '', False


def _unquote_param_name(text):
    """参数名允许写成字符串字面量（``"选项A"=1``）；非字符串原样返回。"""
    if len(text) >= 2 and text[0] in '"\'' and text[-1] == text[0]:
        try:
            value = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            raise AliasSpecError(
                'alias error: 参数名不是合法字符串字面量: %r' % text)
        if not isinstance(value, str) or not value:
            raise AliasSpecError(
                'alias error: 参数名必须是非空字符串: %r' % text)
        return value
    return text


def _parse_signature_params(signature):
    """把 ``x, y=3`` 解析成 ``(可绑定名列表, 默认值 dict)``。

    默认值必须 ``ast.literal_eval`` 可求值（R2）；``*args`` / ``**kwargs`` /
    keyword-only / positional-only / 类型注解一律拒绝（R1）；``_alias_arg``
    是保留名（R4）。
    """
    if not signature or not signature.strip():
        return [], {}
    params, defaults = [], {}
    for raw in _split_top_level(signature, ','):
        item = raw.strip()
        if not item:
            raise AliasSpecError(
                'alias error: 参数列表存在空参数: %r' % signature)
        if item == '*':
            raise AliasSpecError(
                'alias error: 不支持 keyword-only（* 分隔）: %r' % item)
        if item == '/':
            raise AliasSpecError(
                'alias error: 不支持 positional-only（/ 分隔）: %r' % item)
        if item.startswith('*'):
            raise AliasSpecError(
                'alias error: 不支持变长参数 *args/**kwargs: %r' % item)
        left, right, has_default = _partition_top_level(item, '=')
        raw_name = left.strip()
        if not raw_name:
            raise AliasSpecError('alias error: 参数缺少名字: %r' % item)
        if ':' in raw_name:
            raise AliasSpecError(
                'alias error: 不支持类型注解（HTTP 侧零 Python 知识）: %r' % item)
        name = _unquote_param_name(raw_name)
        # 参数字面量会成为 body 里的 Python 变量名，必须能直接写出：空白 /
        # 控制字符都不允许（名字规则放宽后要在这里单独拒绝）。
        if not is_valid_alias_name(name) or any(ch.isspace() for ch in name):
            raise AliasSpecError(
                'alias error: 非法参数名 %r（不能含空白/控制字符）' % name)
        if name == ALIAS_ARG_NAME:
            raise AliasSpecError(
                'alias error: %r 是带参数调用机制的保留变量，不能作参数名'
                % ALIAS_ARG_NAME)
        if name in params:
            raise AliasSpecError('alias error: 重复参数名 %r' % name)
        params.append(name)
        if has_default:
            try:
                defaults[name] = ast.literal_eval(right.strip())
            except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
                raise AliasSpecError(
                    'alias error: 默认值必须是字面量（ast.literal_eval 可求值）: '
                    '%r=%r' % (name, right.strip()))
    return params, defaults


def _alias_spec_from_decoded(name, signature=None):
    """用**已解码**的名字构造注册规格（引号名字与持久化恢复共用）。

    ``signature`` 非 None 表示 params 模式；否则按名字是否以 ``+`` 结尾
    区分 prefix / plain。名字合法性按解码后的规则（:func:`is_valid_alias_name`）
    校验，因此允许内部空白，但首尾空白与控制字符仍拒绝。
    """
    if not isinstance(name, str) or not name:
        raise AliasSpecError('alias error: 别名名不能为空')
    if signature is not None:
        if name.endswith(ALIAS_PREFIX_SUFFIX):
            raise AliasSpecError(
                'alias error: v1 不支持前缀 + 签名组合: %r' % name)
        if not is_valid_alias_name(name):
            raise AliasSpecError(
                'alias error: 非法别名名 %r（不能为空、首尾空白或含控制字符）'
                % name)
        params, defaults = _parse_signature_params(signature)
        return {
            'name': name, 'mode': 'params',
            'signature': signature or None,
            'params': params, 'defaults': defaults,
        }
    if name.endswith(ALIAS_PREFIX_SUFFIX):
        prefix = name[:-len(ALIAS_PREFIX_SUFFIX)]
        if len(prefix) < ALIAS_PREFIX_MIN_LEN:
            raise AliasSpecError(
                'alias error: 前缀太短（%r 的有效前缀 %r，最少 %d 个字符），'
                '建议 git+、ime+ 这类有意义的前缀'
                % (name, prefix, ALIAS_PREFIX_MIN_LEN))
        if not is_valid_alias_name(prefix):
            raise AliasSpecError(
                'alias error: 非法前缀别名 %r（前缀不能为空或含控制字符）'
                % name)
        return {'name': name, 'mode': 'prefix', 'signature': None,
                'params': [], 'defaults': {}}
    if not is_valid_alias_name(name):
        raise AliasSpecError(
            'alias error: 非法别名名 %r（不能为空、首尾空白或含控制字符）'
            % name)
    return {'name': name, 'mode': 'plain', 'signature': None,
            'params': None, 'defaults': {}}


def parse_alias_signature(text):
    """解析 ``#alias`` 指令行的名字部分，返回注册规格 dict。

    三种形态：

    * ``abc`` → ``{'mode': 'plain'}``（params 稍后由 body 自由变量计算）；
    * ``add(x, y=3)`` → ``{'mode': 'params', 'signature': 'x, y=3', ...}``；
    * ``git+`` → ``{'mode': 'prefix', 'name': 'git+'}``（有效前缀 ``git``）。

    名字含空白 / 换行 / 引号等字符时，指令行里写成 **Python 字符串字面量**
    （``#alias "a b"`` / ``'a b'`` / ``"a\\tb"`` / ``"a\\nb"`` / ``"a\\"b"``），
    字面量之后可以继续跟 ``+`` 或 ``(参数列表)``。解码后的名字允许内部空白，
    但裸名字仍不允许（``#alias a b`` 保持“一行一个名字”的既有错误语义）。

    非法规格抛 :class:`AliasSpecError`，注册表不产生记录（fail fast）。
    """
    if not isinstance(text, str) or not text.strip():
        raise AliasSpecError('usage: #alias <名字> ...')
    name_part = text.strip()
    if name_part[0] in '"\'':
        name, rest = split_string_literal(name_part)
        rest = rest.strip()
        if not rest:
            return _alias_spec_from_decoded(name)
        if rest == ALIAS_PREFIX_SUFFIX:
            return _alias_spec_from_decoded(name + ALIAS_PREFIX_SUFFIX)
        if rest.startswith('(') and rest.endswith(')'):
            return _alias_spec_from_decoded(name, rest[1:-1].strip())
        raise AliasSpecError(
            'alias error: 引号名字后面只能跟 + 或 (参数列表): %r' % name_part)
    if name_part.endswith(')') and '(' in name_part:
        name, _, rest = name_part.partition('(')
        name = name.strip()
        signature = rest[:-1].strip()
        if not name or any(ch.isspace() for ch in name):
            raise AliasSpecError(
                'alias error: 签名名字不能为空或包含空白（空白请用引号字面量，'
                '如 #alias "a b"(x)）: %r' % name_part)
        return _alias_spec_from_decoded(name, signature)
    if any(ch.isspace() for ch in name_part):
        raise AliasSpecError(
            '指令行只允许一个别名名字（名字含空白请写成 Python 字符串字面量，'
            '如 #alias "a b"），收到: %r' % name_part)
    return _alias_spec_from_decoded(name_part)


class _FreeVarCollector(ast.NodeVisitor):
    """收集 body 顶层自由变量（顶层 Load 且未在顶层 Store）。

    函数 / 闭包内部引用的名字**不算**参数（规范 3.3）：那是闭包，运行期
    从持久命名空间解析。函数默认值与装饰器在定义时求值，按顶层读取计入。
    """

    def __init__(self):
        self.loads = set()
        self.stores = set()

    def collect(self, statements):
        for statement in statements:
            self.visit(statement)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load):
            self.loads.add(node.id)
        elif isinstance(node.ctx, (ast.Store, ast.Del)):
            self.stores.add(node.id)

    def _visit_defaults(self, args_node):
        defaults = list(getattr(args_node, 'defaults', []) or [])
        defaults += [item for item in (getattr(args_node, 'kw_defaults', []) or [])
                     if item is not None]
        for default in defaults:
            self.visit(default)

    def visit_FunctionDef(self, node):
        self.stores.add(node.name)
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._visit_defaults(node.args)
        # body 不访问：闭包名运行期从持久命名空间解析

    visit_AsyncFunctionDef = visit_FunctionDef

    # import 绑定名字但不是 Name 节点：不记录成 Store 会把后续的
    # `import asyncio` / `from x import y` 误判成自由变量（进而误判成
    # 可绑定参数 / 必填参数）。
    def visit_Import(self, node):
        for alias in node.names:
            self.stores.add(alias.asname or alias.name.split('.')[0])

    def visit_ImportFrom(self, node):
        for alias in node.names:
            if alias.name == '*':
                continue
            self.stores.add(alias.asname or alias.name)

    def visit_Lambda(self, node):
        self._visit_defaults(node.args)

    def visit_ClassDef(self, node):
        self.stores.add(node.name)
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword.value)


def alias_free_variables(code):
    """返回 body 的顶层自由变量列表（排序、已去掉内置名与保留变量）。

    顶层 ``await`` 的 body 按异步函数体解析，与执行器的 REPL 语义一致。
    body 语法错误抛 ``SyntaxError``（由注册流程转成 R7）。
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        if 'await' not in code:
            raise
        tree = ast.parse('async def __alias_await__():\n'
                         + textwrap.indent(code, '    '))
        collector = _FreeVarCollector()
        collector.collect(tree.body[0].body)
    else:
        collector = _FreeVarCollector()
        collector.collect(tree.body)
    return sorted(collector.loads - collector.stores
                  - _BUILTIN_NAMES - {ALIAS_ARG_NAME})


def match_prefix_alias(aliases, text):
    """在 ``aliases`` 里找**最长**有效前缀别名，返回 ``(record, 剩余串)``。

    剩余串永远是字符串（可能为空，见 C5），并已去掉前导空白。没有任何
    前缀命中返回 ``None``。只看名字以 ``+`` 结尾的记录，所以与 exact /
    ``=arg`` 形态互不干扰。
    """
    if not isinstance(aliases, dict) or not isinstance(text, str):
        return None
    text = text.lstrip()
    best = None
    for name, info in aliases.items():
        if not isinstance(name, str) or not name.endswith(ALIAS_PREFIX_SUFFIX):
            continue
        if not isinstance(info, dict):
            continue
        mode = info.get('mode')
        if mode is not None and mode != 'prefix':
            continue
        prefix = name[:-len(ALIAS_PREFIX_SUFFIX)]
        if len(prefix) < ALIAS_PREFIX_MIN_LEN or not text.startswith(prefix):
            continue
        if best is None or len(prefix) > len(best[0]):
            best = (prefix, info)
    if best is None:
        return None
    prefix, info = best
    return info, text[len(prefix):].lstrip()


def alias_display_name(name, info):
    """列表 / 展示用的名字：params 渲染成 ``add(x, y=3)``，prefix 渲染成 ``git+``。

    名字含空白 / 引号等不能裸写时用 ``repr()`` 加引号（``'a b'``、
    ``'a b'+``），保证 ``#alias`` 的列表输出可以原样粘贴回指令行。
    """
    if not isinstance(name, str):
        return name
    if isinstance(info, dict) and info.get('mode') == 'params' \
            and info.get('signature'):
        return '%s(%s)' % (quote_alias_name(name), info['signature'])
    if name.endswith(ALIAS_PREFIX_SUFFIX):
        return (quote_alias_name(name[:-len(ALIAS_PREFIX_SUFFIX)])
                + ALIAS_PREFIX_SUFFIX)
    return quote_alias_name(name)


def build_alias_record(name_or_spec, code, signature=None, old=None, now=None,
                       decoded_name=False):
    """构造注册记录，返回 ``(name, record)``；规格非法抛异常。

    ``name_or_spec`` 默认是 ``#alias`` 指令行的名字部分（``add(x, y=3)`` /
    ``git+`` / ``abc``）；持久化恢复时改传 ``decoded_name=True`` + 已解码
    的名字 + ``signature``，避免把含空白 / 引号的名字重新拼成指令文本后
    再解析（那样会丢信息甚至解析失败）。
    注册期校验（R1–R7）全部在返回记录之前完成。
    """
    if not isinstance(code, str) or not code.strip():
        raise AliasSpecError('alias error: 别名代码不能为空')
    if decoded_name:
        if signature is not None:
            spec = _alias_spec_from_decoded(name_or_spec, signature)
        else:
            spec = _alias_spec_from_decoded(name_or_spec)
    elif signature is not None:
        spec = parse_alias_signature('%s(%s)' % (name_or_spec, signature))
    else:
        spec = parse_alias_signature(name_or_spec)
    name = spec['name']
    # R7：body 语法错误（顶层 await 由 alias_free_variables 放行）
    free = alias_free_variables(code)
    params = spec['params']
    if spec['mode'] == 'params':
        declare = list(params or [])
        dead = [item for item in declare if item not in free]
        if dead:
            raise AliasSpecError(
                'alias error: 签名参数 %s 在 body 中未被读取（dead param）；'
                'body 自由变量: %r'
                % (', '.join(repr(item) for item in dead), free))
        params = declare
    elif spec['mode'] == 'plain':
        # plain：可绑定名集合 = body 顶层自由变量集（注册时缓存）
        params = free
    else:
        # prefix：无可绑定名，输入一律走 _alias_arg（alias.md 4.1）
        params = []
    now = utc_ms() if now is None else now
    old = old if isinstance(old, dict) else {}
    record = {
        'code': code,
        'mode': spec['mode'],
        'signature': spec['signature'],
        'params': params,
        'defaults': dict(spec['defaults']),
        'created': old.get('created', now),
        'updated': now,
        'hits': old.get('hits', 0),
        'last_used': old.get('last_used'),
    }
    return name, record


class PythonExecutor:
    """在多次请求之间保持状态的 Python 代码片段执行器。

    命名空间模型
    ------------
    ``self.globals_dict`` 和 ``self.locals_dict`` 指向**同一个**字典对象。
    这是 CPython 的 ``exec`` 语义所要求的：由 ``exec`` 创建出来的函数，
    在解析其全局名 / 自由名时，只会在传给 ``exec`` 的 *globals* 字典里
    查找——永远不会查 *locals* 字典。如果两者是不同对象，那么所有模块级
    的名字（import、赋值、def）在由被执行代码定义的函数内部都会变得不可
    见，例如::
        g = 3
        def fa(): return g    # 若 globals/locals 分离，这里会 NameError

    因此公开 API（``__init__`` 和 ``execute``）只暴露一个 ``globals``
    参数；``locals_dict`` 在内部作为别名存在，以便两个名字都可被内省 /
    兼容使用。

    命名空间拷贝策略（``copy_globals``）
    ----------------------------------
    默认 ``copy_globals=False``：执行器**直接持有**调用方传入的字典引用，
    不做任何拷贝。调用方在外部对该字典新增 / 修改的名字（例如启动后才
    赋值的服务端实例）在后续 RPC 中实时可见。MQTT 通道依赖这一语义。

    仅当显式传 ``copy_globals=True`` 时，才对传入字典做一次**浅拷贝**
    （``dict(globals)``），执行器此后与调用方字典彻底脱钩，等价于服务
    启动时拍一张快照。HTTP 通道若需要请求间与调用方 globals 隔离，可
    显式开启；注意浅拷贝只复制顶层键，可变对象仍是共享引用。

    ipy 中可以验证 globals() == locals()
    Out[11]: True

    如果要在函数内部 调用 PythonExecutor 执行时绕过共享命名空间，可以直接赋值 ``self.locals_dict``。
    """

    # 指令关键字：与模块级 list 共享同一对象，运行期改任一引用都立即生效
    alias_keywords = ALIAS_KEYWORDS
    unalias_keywords = UNALIAS_KEYWORDS

    def __init__(self, globals=None, main_loop=None, copy_globals=False, alias=True,
                 trace_interrupt=False):
        # 默认零拷贝：直接持有调用方字典，外部对它的修改实时可见
        # （server_mqtt 通道依赖此行为，启动后才创建的 gms 等名字必须可见）。
        # 仅在 copy_globals=True 时浅拷贝一次，与调用方字典脱钩形成快照。
        if globals is not None:
            self.globals_dict = dict(globals) if copy_globals else globals
        else:
            self.globals_dict = {}

        self.globals_dict.setdefault("__name__", "__rpc_exec__")
        # 别名带参数调用时 body 读 ALIAS_ARG_NAME，值由每次调用按
        # “exact → 空串 / =arg → 参数 / prefix → 剩余串”临时注入，并在
        # finally 中还原或删除（alias.md 10：参数值永不残留）。因此这里
        # 不在持久命名空间里预置该名字，避免遗留一个调用期才该存在的变量。

        # 必须指向同一个对象（原因见类文档字符串）。
        self.locals_dict = self.globals_dict

        self.main_loop = main_loop
        self.lock = threading.RLock()

        # code alias 总开关（默认启用），execute 可按调用覆盖；
        # 注册表：name -> {"code","mode","signature","params","defaults",
        #                  "created","updated","hits","last_used"}
        self.alias = alias
        self.aliases = {}
        # 未知参数策略（executor 级）：False 严格报错（C2）/ True 忽略并
        # 写进返回 dict 的 warnings。默认取模块级 ALIAS_PARAMS_LENIENT。
        self.params_lenient = ALIAS_PARAMS_LENIENT

        # [interrupt] 当前正在执行的工作线程信息（tid / 开始时间 / 代码首行 /
        # kind=async|sync），供 interrupt() 选择中断通道；执行结束即清空。
        self._active_lock = threading.Lock()
        self._active = None

        # --- 事件循环生命周期 ---------------------------------------- #
        # 所有 await 都投递到同一个常驻 loop（懒创建，专用 daemon 线程
        # run_forever）。不能每次 await 新建 loop：run_until_complete 返回后
        # close() 会直接丢弃未完成的任务（fire-and-forget 的 create_task
        # 静默消失），set_event_loop(None) 还会让同线程后续第三方库的
        # get_event_loop() 抛 RuntimeError。
        self._loop = None
        self._loop_thread = None
        self._loop_lock = threading.Lock()
        # asyncio 对任务只持弱引用：fire-and-forget 任务必须有强引用，否则
        # 可能在执行中途被 GC 回收（"Task was destroyed but it is pending"）。
        self._tasks = set()
        # 本轮执行的用户任务（root + 本次代码 create_task 出来的子任务），
        # #interrupt 只取消这一批，不碰历史遗留的后台任务。
        self._run_tasks = None
        # [interrupt] 同步代码的检查点中断开关：安装 sys.settrace，在用户
        # 代码的每条 line 事件上查中断标志。纯 Python 实现、跨解释器可用，
        # 但有性能代价，默认关闭，由构造参数显式打开。
        self.trace_interrupt = bool(trace_interrupt)
        self._abort = threading.Event()

    # ------------------------------------------------------------------ #
    # 公开 API
    # ------------------------------------------------------------------ #

    def execute(self, code,globals=None,format_result=False,alias=None,timeout=999,
                alias_params=None, alias_prefix=True,
                eval_last_expr=True, transient_r=False):
        """执行 ``code``。

        ``globals`` 若提供，应是一个包含**请求级**上下文变量的映射。
        这些变量只在本次调用期间注入共享命名空间，执行完毕后会被还原
        （或删除），因此不会泄漏到持久的 REPL 状态中。

        ``alias_params`` 是**调用方数据**（HTTP query 解析结果）：只允许
        落在别名 record 的可绑定名集合里，并参与 C1/C2 校验；通道上下文
        仍走 ``globals``。为 ``None`` 时按本地调用语义把 ``globals`` 本身
        当作调用方数据（params 别名严格校验，plain 别名保持旧行为）。
        ``alias_prefix=False`` 只关闭前缀匹配（第 ④ 步），exact / ``=arg``
        不受影响。

        注意：整个“保存旧值 → 注入 → 执行 → 还原”的过程都在同一把
        可重入锁内完成。否则并发请求会互相看到对方注入的上下文变量，
        并且还原顺序错乱，导致请求级名字永久泄漏到持久命名空间里。

        code alias
        ----------
        ``alias`` 传 ``None``（默认）时沿用构造参数 ``alias``（默认
        ``True``）。关闭时 ``#alias`` / ``#unalias`` 首行只被当作普通
        注释、整段精确匹配的别名替换也不发生，行为与未引入 alias 前
        完全一致，可用于在个别调用里临时绕过别名（例如确实想执行
        名字恰好等于某别名的变量，或调试别名本身）。

        启用时：首行是 ``#alias`` / ``#unalias``（或 ALIAS_KEYWORDS /
        UNALIAS_KEYWORDS 列表里的任意关键字）时，按增删查改指令处理，
        不走常规执行；define 指令注册成功后会把 body 立即执行一次，
        注册信息附在返回 dict 的 ``alias`` 键上。展开优先级（alias.md
        第 7 章）：``\\`` 转义 → 整段 exact → ``<名字>=<参数>`` → 最长
        前缀别名 → 普通 Python。因此 ``abc+1``、``print(abc)`` 等普通
        代码完全不受别名影响。

        eval_last_expr / transient_r
        ----------------------------
        HTTP 通道的返回约定（见 docs/rpc_executor_http_求值返回.md）：

        - ``eval_last_expr=False``：禁用“最后一条裸表达式自动求值返回”，
          代码按整段执行，结果只取 ``r``；
        - ``transient_r=True``：执行前没有全局 ``r`` 时，代码里临时定义的
          ``r`` 视为请求级变量，执行结束即从命名空间移除（与 ``request`` /
          ``response`` 注入同一生命周期）；已有全局 ``r`` 时仍按普通变量
          读写，修改会保留。

        MQTT / TCP 通道保持默认值（``True`` / ``False``），行为不变。

        timeout
        -------
        最长等待秒数（默认 999，兼容长任务；``None`` 或 ``0`` 表示不超时）。
        执行始终发生在 daemon 工作线程上：

        - 正常结束：返回执行结果 dict，语义与之前完全一致；
        - 超时且代码已在运行：立即返回 ``ok=False`` 且带 ``still_running``
          的超时错误；代码继续在后台运行，执行器**不会**被永久标记 busy
          （后续请求照常排队），需要停下代码请发 ``#interrupt``；
        - 超时仍在排队等锁：本请求作废（后台取到锁后即退出），不会
          晚到执行造成重复副作用。
        """
        if not isinstance(code, str) or not code.strip():
            return {"r": "", "stdout": "", "ok": False, "error": "code is required"}

        # alias=None 沿用实例构造时的总开关
        if alias is None:
            alias = self.alias

        def _job():
            with self.lock:
                self._mark_active(threading.get_ident(), code)
                try:
                    return self._execute_inner(
                        code, globals, format_result, alias,
                        alias_prefix=alias_prefix, alias_params=alias_params,
                        eval_last_expr=eval_last_expr, transient_r=transient_r)
                finally:
                    self._clear_active()

        return self._run_bounded(_job, timeout)

    # ------------------------------------------------------------------ #
    # 异步执行 / 软中断（Ctrl+C 等价）
    # ------------------------------------------------------------------ #

    @staticmethod
    def _safe_callback(callback, payload):
        try:
            callback(payload)
        except Exception:
            traceback.print_exc()

    @staticmethod
    def _resolve_busy_grace(busy_grace):
        """``busy_grace`` -> 秒数；``None``/非法值取模块默认，``<=0`` 关闭。"""
        if busy_grace is None:
            return RPC_BUSY_GRACE
        try:
            grace = float(busy_grace)
        except (TypeError, ValueError):
            return RPC_BUSY_GRACE
        if grace != grace or grace == float("inf"):   # NaN / inf 不可作为等锁上限
            return RPC_BUSY_GRACE
        return grace

    def _busy_payload(self, grace):
        """构造"执行器忙"结果：本请求已拒绝，代码**不会**执行。

        附上正在跑的请求首行与已运行时长，调用方据此判断是哪个请求占着，
        不必再猜"是网络断了还是设备卡了"。
        """
        with self._active_lock:
            active = dict(self._active) if self._active else None
        detail = ""
        running_for = None
        head = None
        if active:
            started = active.get("started_at")
            if isinstance(started, (int, float)):
                running_for = round(max(0.0, time.monotonic() - started), 1)
            head = active.get("code_head") or None
            if head:
                detail = f"；正在执行: {head!r}"
            if running_for is not None:
                detail += f"（已运行 {running_for}s）"
        return {
            "r": None, "stdout": "", "ok": False,
            "error": (f"executor busy: 上一个请求仍在执行，等待执行权超过 {grace}s，"
                      f"本请求已拒绝且不会执行{detail}；"
                      f"可先发 #interrupt 中断该请求，或稍后重试"),
            "busy": True,
            "running_for": running_for,
            "active_code_head": head,
        }

    def _mark_active(self, tid, code=None):
        head = ""
        if isinstance(code, str) and code.strip():
            head = code.strip().splitlines()[0][:120]
        with self._active_lock:
            self._active = {
                "tid": tid,
                "started_at": time.monotonic(),
                "code_head": head,
                "kind": "sync",
            }

    def _clear_active(self):
        with self._active_lock:
            self._active = None
        self._abort.clear()

    def _bind_async_interrupt(self, loop, tasks, holder):
        """登记本轮异步执行的中断句柄（loop / 用户任务集合 / root task 槽位）。

        必须在协程真正开跑之前调用，否则 interrupt() 会把异步任务当成
        同步代码去注入 ctypes 异常（打在阻塞在 future.result() 的 worker
        线程上，对用户协程毫无作用）。
        """
        with self._active_lock:
            if self._active is not None:
                self._active.update(kind="async", loop=loop,
                                    tasks=tasks, holder=holder)

    def _unbind_async_interrupt(self):
        with self._active_lock:
            if self._active is not None:
                self._active.update(kind="sync", loop=None, tasks=None, holder=None)

    def interrupt(self):
        """中断正在执行的任务（等价于终端里的 Ctrl+C）。

        按执行类型分流：

        - 异步代码（``await``）：向常驻 loop 投递 ``Task.cancel()``，
          ``CancelledError`` 在下一个 await 点抛出。这是首选手段，不会
          撕裂事件循环内部状态；若用户代码吞掉 ``CancelledError``，
          则无法强制停止（不会再升级成 ctypes 去炸 loop 线程）。
        - 同步代码：``trace_interrupt=True`` 时先置检查点标志，由
          ``sys.settrace`` 在用户代码的下一条 line 事件处抛
          ``KeyboardInterrupt``（纯 Python、跨解释器）；同一任务上再发
          一次 ``#interrupt`` 视为"检查点没命中"（多半阻塞在 C 调用里），
          升级为 ``PyThreadState_SetAsyncExc``。开关关闭时直接用 ctypes。
        - 阻塞在 ``time.sleep`` / socket / 子进程等 C 调用时，以上三种方式
          都不会立即生效，只能靠调用方自带超时或进程级隔离。

        注意：本方法绕过执行队列与自锁，因此在 worker 线程里同步调用也可
        对**另一个**正在执行的任务生效；本任务自己持锁时调用会中断自己。
        """
        with self._active_lock:
            active = dict(self._active) if self._active else None
        if not active or active.get("tid") is None:
            return {"ok": False, "interrupted": 0, "error": "no running execution"}

        if active.get("kind") == "async":
            return self._interrupt_async(active)

        if self.trace_interrupt:
            if not self._abort.is_set():
                self._abort.set()
                return {
                    "ok": True, "interrupted": 1, "mode": "trace",
                    "tid": active.get("tid"),
                    "code_head": active.get("code_head", ""),
                    "running_for": round(
                        time.monotonic() - active.get("started_at", 0.0), 2),
                    "note": "已置检查点标志，用户代码下一条 line 事件处抛出"
                            " KeyboardInterrupt；阻塞在 C 调用时不会立即生效，"
                            "再发一次 #interrupt 升级为 ctypes 注入",
                }
            # 上一发检查点未命中（多半卡在 C 调用里）：升级为 ctypes
        return self._interrupt_ctypes(active)

    def _interrupt_async(self, active):
        loop = active.get("loop")
        holder = active.get("holder") or {}
        tasks = active.get("tasks") or ()
        if loop is None or loop.is_closed():
            return {"ok": False, "interrupted": 0, "tid": active.get("tid"),
                    "error": "event loop 已关闭，无法取消任务"}

        def _cancel():
            # root 由 _run_coroutine 的 _managed 协程登记；子任务由本执行器
            # 的 task factory 收集。取消顺序无关，Task.cancel() 幂等。
            targets = []
            root = holder.get("task")
            if root is not None:
                targets.append(root)
            for task in list(tasks):
                if task not in targets:
                    targets.append(task)
            for task in targets:
                if not task.done():
                    task.cancel()

        try:
            loop.call_soon_threadsafe(_cancel)
        except RuntimeError as error:
            return {"ok": False, "interrupted": 0, "tid": active.get("tid"),
                    "error": f"无法投递取消请求：{error}"}
        future = active.get("future")
        if future is not None:
            # 协程还在 loop 队列里没开跑时 concurrent future 可直接取消；
            # 已在运行则返回 False，交由 Task.cancel() 处理。
            future.cancel()
        return {
            "ok": True, "interrupted": 1, "mode": "asyncio",
            "tid": active.get("tid"),
            "code_head": active.get("code_head", ""),
            "running_for": round(
                time.monotonic() - active.get("started_at", 0.0), 2),
            "note": "已向事件循环投递 Task.cancel()；CancelledError 在下一个"
                    " await 点生效，被用户代码吞掉时无法强制停止",
        }

    def _interrupt_ctypes(self, active):
        """兜底通道：``PyThreadState_SetAsyncExc`` 注入 KeyboardInterrupt。

        CPython 私有 API（文档明确写 "To prevent naive misuse, you must
        write your own C extension to call this"）：只在字节码边界生效，
        可能在 with/锁的清理路径中间抛出。仅作为 trace 检查点不可用时的
        最后手段，且只支持 CPython。
        """
        tid = int(active["tid"])
        if sys.implementation.name != "cpython":
            return {"ok": False, "interrupted": 0, "tid": tid, "mode": "ctypes",
                    "error": "ctypes 中断依赖 CPython 私有 API，当前解释器 "
                             f"{sys.implementation.name} 不支持；请开启 "
                             "trace_interrupt 或改用进程级隔离"}
        try:
            # 该 API 只做"给目标线程挂一个待抛异常"，具体抛出发生在目标线程
            # 下一次回到字节码循环时；返回值是被修改的 thread state 数。
            api = ctypes.pythonapi.PyThreadState_SetAsyncExc
            api.argtypes = [ctypes.c_ulong, ctypes.py_object]
            api.restype = ctypes.c_int
            count = api(ctypes.c_ulong(tid), ctypes.py_object(KeyboardInterrupt))
        except Exception as error:
            return {"ok": False, "interrupted": 0, "tid": tid, "mode": "ctypes",
                    "error": f"interrupt failed: {error}"}
        if count and count > 1:
            # 只应有 1 个；数量 >1 说明 tid 冲突，按 CPython 建议回滚
            api(ctypes.c_ulong(tid), None)
        return {
            "ok": bool(count),
            "interrupted": int(count or 0),
            "mode": "ctypes",
            "tid": tid,
            "code_head": active.get("code_head", ""),
            "running_for": round(time.monotonic() - active.get("started_at", 0.0), 2),
            "note": "KeyboardInterrupt 已注入；阻塞在 C 调用"
                    "（sleep/socket/子进程）时不会立即生效",
        }

    def execute_async(self, code, on_done, timeout=999, format_result=False,
                      alias=None, alias_params=None, alias_prefix=True,
                      eval_last_expr=True, transient_r=False, busy_grace=None):
        """异步执行 ``code``，立刻返回，结果经 ``on_done`` 回调一次。

        设计目的：MQTT 分发线程只做"收包 → 入队 → 立刻返回"，执行与回包
        都发生在线程池里，paho 的网络线程（心跳/keepalive/其他 topic）永不
        被用户代码阻塞。

        ``on_done(payload)`` 保证**恰好调用一次**：
        - 正常结束：真实结果 dict（结构同 :meth:`execute`）；
        - 超过 ``timeout``（>0 秒）：``ok=False, still_running=True`` 的超时
          结果，代码继续在后台运行（可用 :meth:`interrupt` 中断），迟到的
          真实结果不再回调；
        - 排队等执行权超过 ``busy_grace``（>0 秒）：``ok=False, busy=True``
          的拒绝结果，本次代码**不会执行**（不会晚到产生副作用），回包里带
          正在跑的代码首行与已运行时长，便于调用方判断是哪个请求占着；
        - ``timeout`` 为 ``None`` 或 ``0``：不设超时，只等真实结果。

        ``busy_grace`` 为 ``None`` 时取模块默认 :data:`RPC_BUSY_GRACE`
        （1s）；``<=0`` 关闭忙判定（一直排队等锁，旧行为）。为避免把"没执行"
        误报成"仍在后台运行"，宽限会被夹到 ``timeout`` 的一半以内。

        返回 ``True`` 表示已受理（结果一定回调），``False`` 表示队列已满
        （此时 on_done 已收到 busy 错误）。
        """
        if not isinstance(code, str) or not code.strip():
            self._safe_callback(on_done, {
                "r": "", "stdout": "", "ok": False, "error": "code is required"})
            return False
        if alias is None:
            alias = self.alias
        grace = self._resolve_busy_grace(busy_grace)
        if grace > 0:
            try:
                limit = float(timeout) if timeout is not None else 0.0
            except (TypeError, ValueError):
                limit = 0.0
            if limit > 0:
                # 忙判定必须早于总超时：否则本请求明明没执行，客户端却会收到
                # "timed out + still_running"（代码其实没在跑）的误导性回包。
                grace = min(grace, limit / 2.0)

        state = {"fired": False}
        state_lock = threading.Lock()
        timer = {"t": None}

        def _fire(payload):
            with state_lock:
                if state["fired"]:
                    return False
                state["fired"] = True
                timer_ref = timer["t"]
            if timer_ref is not None:
                try:
                    timer_ref.cancel()
                except Exception:
                    pass
            self._safe_callback(on_done, payload)
            return True

        try:
            if timeout is not None and float(timeout) > 0:
                limit = float(timeout)
                t = threading.Timer(limit, lambda: _fire({
                    "r": None, "stdout": "", "ok": False,
                    "error": f"execution timed out after {timeout}s；"
                             f"代码仍在后台运行，可发送 #interrupt 中断"
                             f"（阻塞在 C 调用/子进程时可能无法中断）",
                    "still_running": True, "timeout": timeout}))
                t.daemon = True
                timer["t"] = t
                t.start()
        except (TypeError, ValueError):
            self._safe_callback(on_done, {
                "r": None, "stdout": "", "ok": False,
                "error": f"invalid timeout: {timeout!r}"})
            return False

        def _job():
            # 忙判定：等锁超过宽限就立刻拒绝并作废，绝不晚到执行。
            if grace > 0:
                if not self.lock.acquire(timeout=grace):
                    _fire(self._busy_payload(grace))
                    return
            else:
                self.lock.acquire()
            result = {"r": None, "stdout": "", "ok": False,
                      "error": "executor internal: job did not produce result"}
            try:
                self._mark_active(threading.get_ident(), code)
                try:
                    with self._checkpoint_guard():
                        result = self._execute_inner(
                            code, None, format_result, alias,
                            alias_prefix=alias_prefix, alias_params=alias_params,
                            eval_last_expr=eval_last_expr, transient_r=transient_r)
                except BaseException:
                    result = {"r": None, "stdout": "", "ok": False,
                              "error": traceback.format_exc()}
                finally:
                    self._clear_active()
            finally:
                self.lock.release()
            _fire(result)

        if not _get_exec_pool().submit(_job):
            _fire({"r": None, "stdout": "", "ok": False,
                   "error": f"executor busy: 后台执行队列已满"
                            f"（{EXEC_POOL_MAX_PENDING} 个待办），本请求已拒绝"})
            return False
        return True

    def _run_bounded(self, job, timeout):
        """在 daemon 工作线程里执行 job，最多等 ``timeout`` 秒。

        ``timeout`` 为 ``None`` 或 ``<=0`` 时同步直跑（不超时，旧行为）。
        job 自身持 self.lock，串行语义与旧版完全一致；锁由工作线程持有，
        调用线程超时先行返回不会破坏命名空间串行性——仍在运行的后台代码
        独占锁，新请求继续排队（不再被永久拒绝），绝不与之交错执行。

        超时只返回 ``still_running=True`` 的错误，执行器不会进入永久 busy；
        需要真正停下代码请用 :meth:`interrupt`。
        """
        if timeout is None or (isinstance(timeout, (int, float)) and timeout <= 0):
            with self._checkpoint_guard():
                return job()

        result = {}
        done = threading.Event()
        started = threading.Event()
        abandoned = threading.Event()

        def _work():
            try:
                with self.lock:
                    # 先 started 再查 abandoned，调用方则先 abandoned 再查
                    # started：双检次序保证两者判定一致——调用方判"未开始
                    # →作废"时，worker 要么还没到这行（必见作废退出），要么
                    # 已 set started（调用方会看到并转入超时路径），不存在
                    # "调用方已宣布作废、job 仍晚到执行"的窗口。
                    started.set()
                    if abandoned.is_set():
                        return          # 等锁期间调用方已超时作废本请求
                    with self._checkpoint_guard():
                        result["v"] = job()
            except BaseException:       # job 自带兜底返回 dict，这里再保险一层
                result["v"] = {"r": None, "stdout": "", "ok": False,
                               "error": traceback.format_exc()}
            finally:
                done.set()

        if not _get_exec_pool().submit(_work):
            return {"r": None, "stdout": "", "ok": False,
                    "error": f"executor busy: 后台执行队列已满"
                             f"（{EXEC_POOL_MAX_PENDING} 个待办），本请求已拒绝"}

        def _result_or_internal_error(v):
            # worker 在 started 后撞见作废标志退出时不产生结果：仍须返回
            # 结构完整的错误 dict，绝不让 execute 返回 None 破坏通道封装
            if isinstance(v, dict):
                return v
            return {"r": None, "stdout": "", "ok": False,
                    "error": "executor internal: no result produced "
                             "(request aborted before job started)"}

        if done.wait(timeout):
            return _result_or_internal_error(result.get("v"))
        # 先标作废再判断是否已开始（与 worker 的次序配对，见 _work 注释）
        abandoned.set()
        if started.is_set():
            # 代码已在运行且超时：立即返回明确错误，但不锁死执行器。
            # 后台代码继续持锁运行，结束后自动恢复；调用方可再发 #interrupt。
            if done.is_set():
                # 最后瞬间跑完：正常取结果
                return _result_or_internal_error(result.get("v"))
            return {"r": None, "stdout": "", "ok": False,
                    "error": f"execution timed out after {timeout}s；"
                             f"代码仍在后台运行，可发送 #interrupt 中断"
                             f"（阻塞在 C 调用/子进程时可能无法中断）",
                    "still_running": True, "timeout": timeout}
        # 尚未开始：作废生效，worker 必然在 started 后查到作废并退出
        return {"r": None, "stdout": "", "ok": False,
                "error": f"executor busy: 等待上一个执行释放锁超过 {timeout}s，"
                         f"本请求已作废（不会被延迟执行）"}

    def _execute_inner(self, code, globals=None, format_result=False, alias=True,
                       alias_prefix=True, alias_params=None,
                       eval_last_expr=True, transient_r=False):
        """execute 的同线程同步版（含 alias 指令解析与递归）。

        调用方必须已持有 self.lock（工作线程 / alias 定义即执行的递归）。
        _alias_define 的递归必须走这里：若再进公开 execute 会另起工作
        线程排队等自己已持有的锁，直到超时。
        """
        if alias:
            directive = self._parse_alias_directive(code)
            if directive is not None:
                return self._handle_alias_directive(
                    directive, globals, format_result, alias,
                    alias_prefix=alias_prefix, alias_params=alias_params,
                    eval_last_expr=eval_last_expr, transient_r=transient_r)
        return self._execute_code_locked(
            code, globals, format_result, alias,
            alias_prefix=alias_prefix, alias_params=alias_params,
            eval_last_expr=eval_last_expr, transient_r=transient_r)

    def _execute_code_locked(self, code, globals=None, format_result=False, alias=True,
                             alias_prefix=True, alias_params=None,
                             eval_last_expr=True, transient_r=False):
        """execute 的常规执行主体：alias 展开 / 请求级注入 / 执行 / 还原。

        调用方必须已持有 self.lock。返回结构见 execute 文档。别名的参数
        绑定（C1/C2）与注入全部在锁内、真正执行之前完成；默认值与调用方
        数据都走既有的“保存旧值 → 注入 → finally 还原”管线，所以参数值
        永不残留在持久命名空间里（规范 4.3 / 4.5）。
        """
        output = _BoundedStdout()

        def stdout_text():
            # 截断标注放在保留内容末尾，调用方一眼能看出 stdout 不完整
            text = output.getvalue()
            if output.truncated:
                text += (
                    f"\n...[stdout truncated: kept first {output.max_chars} chars,"
                    f" {output.dropped_chars} chars dropped]"
                )
            return text

        merged_globals = dict(globals) if isinstance(globals, dict) else {}
        warnings = []
        if alias:
            # provided（HTTP query）与本地 globals 的语义差别交给 _expand_alias：
            # 前者是显式调用方数据（plain 别名也做 C1/C2），后者对 plain 别名
            # 保持历史行为（任意请求级上下文注入都不报未知参数）。
            data = alias_params if alias_params is not None else merged_globals
            expansion = self._expand_alias(
                code, available=merged_globals, data=data,
                explicit=alias_params is not None, alias_prefix=alias_prefix)
            if expansion.error is not None:
                return expansion.error
            code = expansion.code
            merged_globals.update(expansion.injected)
            warnings = expansion.warnings
        saved = {}
        injected = []
        # 执行前是否已有全局 r：决定 transient_r 下本次的 r 是“请求级”还是
        # “全局变量”。放在注入之前快照，请求级 r 的清理因此只看真实持久态。
        had_global_r = "r" in self.globals_dict
        try:
            for k, v in merged_globals.items():
                if k in self.globals_dict:
                    saved[k] = self.globals_dict[k]
                self.globals_dict[k] = v
                injected.append(k)

            try:
                with _redirect_stdout(output):
                    result = self._execute(code, eval_last_expr=eval_last_expr)
                if format_result: #让 r始终是 str 对象
                    # 参数名 format_result 遮蔽了模块级同名函数，经 sys.modules 取原函数；
                    # 非 JSON 可序列化对象（如 sys 模块）在此统一转为字符串
                    result = sys.modules[__name__].format_result(result)
                execution = {
                    "r": result,
                    "stdout": stdout_text(),
                    "ok": True,
                }
                if warnings:
                    execution["warnings"] = warnings
                return execution
            except (Exception, SystemExit): # 修复点：增加捕获 SystemExit，防止直接 kill server
                return {
                    "r": None,
                    "stdout": stdout_text(),
                    "ok": False,
                    "error": traceback.format_exc(),
                }
        finally:
            # 还原 / 删除请求级名字。仍在锁内，保证其他线程不会在
            # 我们还原到一半时观察到半成品命名空间。
            for k in injected:
                if k in saved:
                    self.globals_dict[k] = saved[k]
                else:
                    self.globals_dict.pop(k, None)
            # HTTP 的请求级 r（transient_r）：执行前没有全局 r 时，代码里
            # 临时定义的 r 与 request / response 注入同生命周期，请求结束
            # 即移除；已有全局 r 的修改则保留（等价普通全局变量赋值）。
            if transient_r and not had_global_r:
                self.globals_dict.pop("r", None)

    # ------------------------------------------------------------------ #
    # code alias：#alias / #unalias 指令与别名替换
    # ------------------------------------------------------------------ #
    # 语法与语义以仓库根目录 alias.md 为唯一规范；关键字取自
    # ALIAS_KEYWORDS / UNALIAS_KEYWORDS（list，可运行期增删）：
    #   #alias                    列出全部别名（按模式渲染名字）
    #   #alias abc                查询单个别名（完整记录含 mode/params/hits）
    #   #alias abc ⏎ <code>       增 / 改：注册并立即执行一次 body（plain）
    #   #alias add(x, y=3) ⏎ ...  增 / 改：params 别名（签名 + 默认值）
    #   #alias git+ ⏎ ...         增 / 改：prefix 别名（git 开头的输入都命中）
    #   #unalias abc [def ...]    删：支持一次删多个；不存在则报错
    #   abc                       用：整段 exact 命中，替换为 body 再执行
    #   abc=<参数>                用：参数原样写进 _alias_arg（不参与 params）
    #   git status                用：最长前缀别名命中，剩余串进 _alias_arg
    #   \abc                      用：剥掉 \ 后原样执行，完全跳过别名展开
    # 指令行必须是非空首行；其后的所有行整体作为 body（自动 dedent）。
    # ------------------------------------------------------------------ #

    def _parse_alias_directive(self, code):
        """识别首行 ``#<关键字> ...`` 指令，返回 dict 或 None。

        返回 ``{"kind": "alias"|"unalias", "arg": str, "body": str}``；
        首行不是指令时返回 ``None``，代码按普通路径执行。纯解析不改
        状态，无需持锁。
        """
        head, _, body = code.lstrip().partition("\n")
        token = head.strip()
        if not token.startswith("#"):
            return None
        words = token[1:].split(None, 1)
        if not words:
            return None
        keyword, arg = words[0], (words[1].strip() if len(words) > 1 else "")
        # alias 优先于 unalias 匹配：两个 list 有重叠元素时按 alias 语义解析
        if keyword in self.alias_keywords:
            return {"kind": "alias", "arg": arg, "body": body}
        if keyword in self.unalias_keywords:
            return {"kind": "unalias", "arg": arg, "body": body}
        return None

    def _handle_alias_directive(self, directive, globals=None, format_result=False,
                                alias=True, alias_prefix=True, alias_params=None,
                                eval_last_expr=True, transient_r=False):
        """按指令 kind 分发增删查改。调用方（execute）已持有 self.lock。"""
        if directive["kind"] == "unalias":
            return self._alias_unalias(directive["arg"])

        body = textwrap.dedent(directive["body"]).strip()
        arg = directive["arg"].strip()
        if not arg:
            if body:
                return self._alias_error(
                    "usage: #<关键字> <名字> 换行 <代码>；#<关键字> 查全部，"
                    "#<关键字> <名字> 查单个"
                )
            return self._alias_list_all()
        if body:
            return self._alias_define(
                arg, body, globals, format_result, alias,
                alias_prefix=alias_prefix, alias_params=alias_params,
                eval_last_expr=eval_last_expr, transient_r=transient_r)
        # 查询：允许写成签名形态（#alias add(x, y=3)），按名字查，签名只做展示容错
        try:
            spec = parse_alias_signature(arg)
        except AliasSpecError as error:
            return self._alias_error(str(error))
        return self._alias_show(spec["name"])

    _AliasExpansion = collections.namedtuple(
        '_AliasExpansion', 'code injected warnings error')

    def _expand_alias(self, code, available=None, data=None, explicit=False,
                      alias_prefix=True):
        """按 alias.md 第 7 章顺序展开整段输入，返回 _AliasExpansion。

        ① 转义：首字符 ``\\`` → 剥掉后原样执行（后续步骤全跳过）；
        ② exact：整段等于别名名（params 别名在这里做参数绑定 4.3）；
        ③ ``=arg``：``<名>=<参数>``，参数原样进 ``_alias_arg``，不参与
            params 注入（正交机制）；
        ④ prefix（``alias_prefix=False`` 时跳过）：最长有效前缀优先；
        ⑤ 都不命中：原样返回，交给普通 Python 执行。

        ``available`` 是本次执行可见的请求级变量（通道上下文 + 本地
        globals），``data`` 是调用方数据，``explicit=True`` 表示 data 来自
        外部通道（HTTP query）：此时 plain 别名也做 C1/C2 校验。
        失败返回 ``error`` 字段非空的展开结果，由调用方当作 ok=False 返回。
        """
        text = code.strip()
        expansion = self._AliasExpansion(code, {}, [], None)
        # ① 转义：\git status → 字面执行（不展开任何模式）
        if text.startswith(ALIAS_ESCAPE):
            literal = code.lstrip()[len(ALIAS_ESCAPE):]
            return self._AliasExpansion(literal, {}, [], None)

        # ② exact：整段等于记录名（含 prefix 记录名本身，如 "git+"）
        info = self.aliases.get(text)
        if isinstance(info, dict):
            self._mark_alias_used(info)
            injected = {ALIAS_ARG_NAME: ''}
            warnings = []
            bindable = info.get('params')
            mode = info.get('mode') or ('prefix' if text.endswith(
                ALIAS_PREFIX_SUFFIX) else 'plain')
            # params 别名永远严格；plain 别名只在通道显式给数据时严格
            # （本地 globals 对 plain 保持历史注入行为，见规范 12 兼容性）
            if isinstance(bindable, list) and (mode == 'params' or explicit):
                bound, warnings, error = self._bind_alias_params(
                    info, text, data, available, mode)
                if error is not None:
                    return self._AliasExpansion(None, None, None, error)
                injected.update(bound)
            elif isinstance(bindable, list) and isinstance(data, dict):
                # 旧记录 / 手工挂载：不校验，按普通请求级变量注入
                injected.update(data)
            elif explicit and isinstance(data, dict):
                injected.update(data)
            return self._AliasExpansion(
                info.get('code', ''), injected, warnings, None)

        # ③ <别名>=<参数>：参数原样写进 _alias_arg，不做 params 注入
        call = split_alias_call(text)
        if call is not None:
            name, arg = call
            info = self.aliases.get(name)
            if isinstance(info, dict):
                self._mark_alias_used(info)
                return self._AliasExpansion(
                    info.get('code', ''), {ALIAS_ARG_NAME: arg}, [], None)

        # ④ prefix：最长前缀优先；剩余串（去前导空白）进 _alias_arg
        if alias_prefix:
            matched = match_prefix_alias(self.aliases, text)
            if matched is not None:
                info, remainder = matched
                self._mark_alias_used(info)
                return self._AliasExpansion(
                    info.get('code', ''), {ALIAS_ARG_NAME: remainder}, [], None)

        # ⑤ fallback：abc+1、print(abc) 等普通代码完全不受别名影响
        return expansion

    def _mark_alias_used(self, info):
        info["hits"] = info.get("hits", 0) + 1
        info["last_used"] = utc_ms()

    def _bind_alias_params(self, info, name, data, available, mode):
        """校验并合并一次 params 调用的实参（规范 4.3 ①②③）。

        返回 ``(merged, warnings, error)``；``error`` 非空表示调用失败
        （C1 缺必填 / C2 未知参数），调用方直接把它当作执行结果返回。
        """
        bindable = list(info.get('params') or [])
        defaults = dict(info.get('defaults') or {})
        provided = dict(data) if isinstance(data, dict) else {}
        warnings = []
        unknown = [key for key in provided if key not in bindable]
        if unknown:
            if self.params_lenient:
                warnings.append('未知参数已忽略: %r；别名 %r 可绑定: %r'
                                % (unknown, name, bindable))
                for key in unknown:
                    provided.pop(key, None)
            else:
                return {}, warnings, {
                    'r': None, 'stdout': '', 'ok': False,
                    'error': 'alias param error: 未知参数 %r；别名 %r 可绑定: %r'
                             % (unknown, name, bindable),
                }
        # C1：签名声明里没有默认值的名字必须由调用方提供；plain 别名的
        # 自由变量按“程序语义”允许从持久命名空间 / 通道上下文取到。
        missing = []
        for param in bindable:
            if param in defaults or param in provided:
                continue
            if mode != 'params' and (
                    param in (available or {}) or param in self.globals_dict):
                continue
            missing.append(param)
        if missing:
            return {}, warnings, {
                'r': None, 'stdout': '', 'ok': False,
                'error': 'alias param error: 缺少必填参数 %r（声明: %s）'
                         % (missing, self._alias_declaration(name, info)),
            }
        merged = dict(defaults)
        merged.update(provided)
        return merged, warnings, None

    @staticmethod
    def _alias_declaration(name, info):
        """错误信息里的声明原文：params 用签名，其余用“别名 + 可绑定集”。

        两种写法都带别名名，满足 alias.md 5.3（错误里必须能定位到别名）。
        """
        if info.get('signature'):
            return '%s(%s)' % (quote_alias_name(name), info['signature'])
        return '%r 可绑定 %r' % (name, list(info.get('params') or []))

    def _alias_define(self, name_or_spec, body, globals=None, format_result=False,
                      alias=True, alias_prefix=True, alias_params=None,
                      eval_last_expr=True, transient_r=False):
        """注册（重名覆盖，保留 created / hits 计数）并立即执行一次 body。

        注册期校验（R1–R7）全部在写注册表之前完成，失败时注册表不产生
        记录；body 运行报错不影响注册结果（语法错误才拒绝保存）。请求级
        ``globals`` 透传给 body 的执行，因此定义时可见的上下文变量在
        “定义即执行”这一次运行里同样可用、执行后同样被还原；params 别名
        的默认值也会注入这一次运行。
        """
        try:
            spec = parse_alias_signature(name_or_spec)
        except AliasSpecError as error:
            return self._alias_error(str(error))
        old = self.aliases.get(spec['name'])
        try:
            name, record = build_alias_record(name_or_spec, body, old=old)
        except AliasSpecError as error:
            return self._alias_error(str(error))
        except SyntaxError:
            # 顶层 await 已被 alias_free_variables 放行；其余语法错误拒绝保存
            return self._alias_error(
                "别名代码语法错误，未保存:\n" + traceback.format_exc())

        self.aliases[name] = record
        run_globals = dict(globals) if isinstance(globals, dict) else {}
        if record['mode'] == 'params':
            run_globals.update(record['defaults'])
        # 无参调用参数复位为 ''：定义即执行这一次也不该读到旧参数
        run_globals[ALIAS_ARG_NAME] = ''
        # 定义即执行这一次没有任何调用方数据：params 别名的必填参数、
        # plain / prefix 别名在命名空间里还拿不到的自由变量，硬跑只会
        # 得到 NameError；跳过这一次执行，但注册结果照样返回 ok=True，
        # 避免 HTTP /<别名> 定义后返回 500 让人以为没存上。
        if record['mode'] == 'params':
            missing = [item for item in (record['params'] or [])
                       if item not in record['defaults']]
            reason = '缺少必填参数 %r' % (missing,)
        else:
            # plain 的可绑定集已缓存；prefix 按规范无可绑定名（4.1），
            # 这里临时算自由变量只为判断“定义即执行”是否拿得到值。
            free = (record['params'] if record['mode'] == 'plain'
                    else alias_free_variables(body))
            missing = [item for item in (free or [])
                       if item not in run_globals
                       and item not in self.globals_dict]
            reason = '缺少自由变量 %r' % (missing,)
        if missing:
            execution = self._alias_result(
                "alias '%s' saved（%s，定义即执行已跳过）"
                % (alias_display_name(name, record), reason))
        else:
            # 定义即执行：注册信息附在 alias 键上，执行结果保持普通返回结构，
            # 两条传输通道（HTTP / MQTT）对此都无需特判。alias / 前缀开关透传，
            # 逐调用启用 alias 时 body 内的别名替换行为与调用方一致。
            # 递归走 _execute_inner（同线程、已持锁）：再进公开 execute 会
            # 另起工作线程排队等自己持有的锁，直到超时。
            execution = self._execute_inner(
                body, globals=run_globals, format_result=format_result, alias=alias,
                alias_prefix=alias_prefix, alias_params=None,
                eval_last_expr=eval_last_expr, transient_r=transient_r)
        execution["alias"] = {
            "action": "updated" if old else "saved",
            "name": name,
            "code": body,
            "mode": record['mode'],
            "signature": record['signature'],
            "params": list(record['params']),
            "defaults": dict(record['defaults']),
        }
        return execution

    def _alias_show(self, name):
        info = self.aliases.get(name)
        if info is None:
            known = ", ".join(sorted(self.aliases)) or "(none)"
            return self._alias_error(f"alias '{name}' not found; known: {known}")
        return self._alias_result(
            {"name": name, **info}, alias={"action": "show", "name": name}
        )

    def _alias_list_all(self):
        # 按模式渲染名字：plain `hi` / params `add(x, y=3)` / prefix `git+`
        listing = {alias_display_name(name, info): info.get("code", "")
                   for name, info in sorted(self.aliases.items())}
        return self._alias_result(listing, alias={"action": "list", "count": len(listing)})

    def _alias_unalias(self, arg):
        # 引号感知分词："a b" 整体算一个名字，与 #alias "a b" 对称
        try:
            names = split_alias_names(arg)
        except AliasSpecError as error:
            return self._alias_error(str(error))
        if not names:
            return self._alias_error(
                "usage: #<unalias关键字> <名字> [<名字> ...]；一次可删多个，"
                "含空白/转义的名字用 Python 字符串字面量（如 #unalias \"a b\"）"
            )
        deleted, missing = [], []
        for name in names:
            (deleted if self.aliases.pop(name, None) is not None else missing).append(name)
        if not deleted:
            return self._alias_error(f"alias not found: {missing}")
        return self._alias_result(
            {"deleted": deleted, "missing": missing},
            alias={"action": "unalias", "deleted": deleted, "missing": missing},
        )

    @staticmethod
    def _alias_result(r, **extra):
        result = {"r": r, "stdout": "", "ok": True}
        result.update(extra)
        return result

    @staticmethod
    def _alias_error(message):
        return {"r": None, "stdout": "", "ok": False, "error": message}

    # ------------------------------------------------------------------ #
    # 内部执行逻辑
    # ------------------------------------------------------------------ #

    def _execute(self, code, eval_last_expr=True):
        # 顶层的 ``await`` 会让 ``ast.parse(..., mode="exec")`` 抛出
        # SyntaxError；这种情况下回退到异步路径。
        try:
            tree = ast.parse(code, filename="<rpc>", mode="exec")
        except SyntaxError:
            if "await" in code:
                return self._execute_awaitable(code, eval_last_expr=eval_last_expr)
            raise

        # 裸 ``await`` 同样会让 ``compile`` 抛出。
        try:
            compiled_tree = compile(tree, "<rpc>", "exec")
        except SyntaxError:
            if "await" in code:
                return self._execute_awaitable(code, eval_last_expr=eval_last_expr)
            raise

        # REPL 语义：若最后一条语句是裸表达式，则求值并返回其结果。
        # HTTP 通道传 eval_last_expr=False 关闭该行为，只取 ``r``。
        if eval_last_expr and tree.body and isinstance(tree.body[-1], ast.Expr):
            prefix = ast.Module(body=tree.body[:-1], type_ignores=[])
            if prefix.body:
                exec(
                    compile(prefix, "<rpc>", "exec"),
                    self.globals_dict,
                    self.locals_dict,
                )
            expression = ast.Expression(tree.body[-1].value)
            return eval(
                compile(expression, "<rpc>", "eval"),
                self.globals_dict,
                self.locals_dict,
            )

        exec(compiled_tree, self.globals_dict, self.locals_dict)
        # 若代码片段没有以表达式结尾，则回退到用户自己设置的 ``r``。
        return self.locals_dict.get("r", self.globals_dict.get("r"))

    def _execute_awaitable(self, code, eval_last_expr=True):
        indented_code = textwrap.indent(code, "    ")

        # 检测函数体是否为单个表达式，以便用 ``return (expr)``，
        # 从而对 await 也保留 REPL 行为；HTTP（eval_last_expr=False）
        # 不做该特判，整段执行后只取 ``r``。
        if eval_last_expr:
            try:
                wrapped_tree = ast.parse(f"async def _rpc_async():\n{indented_code}")
                body = wrapped_tree.body[0].body
                is_single_expr = len(body) == 1 and isinstance(body[0], ast.Expr)
            except SyntaxError:
                is_single_expr = False
        else:
            is_single_expr = False

        if is_single_expr:
            # 用 AST 重新生成表达式源码，而不是把原始 code 直接拼进
            # ``return ({code})``：code 里的行内注释（如 ``await foo()  # hi``）
            # 会把右括号吃到注释里，拼出 SyntaxError。ast.unparse 丢掉注释、
            # 保留语义，等价于源码的表达式求值。
            async_code = (
                "async def __rpc_async__():\n"
                f"    return ({ast.unparse(body[0].value)})"
            )
        else:
            async_code = (
                f"async def __rpc_async__():\n{indented_code}\n"
                f"    return locals()"
            )

        exec(async_code, self.globals_dict, self.locals_dict)
        coroutine_function = self.locals_dict.pop("__rpc_async__")
        result = self._run_coroutine(coroutine_function())

        if not is_single_expr:
            # 多语句函数体返回的是函数体内的 locals()（dict）：合并回共享
            # 命名空间后再取 ``r``。这里必须用 is_single_expr 区分，不能
            # 用 isinstance(result, dict)——单表达式返回 dict（如
            # ``await resp.json()``）会被误当成 locals() 合并，既污染
            # 命名空间又把返回值丢掉（r 变成 None）。
            self.locals_dict.update(result)
            return self.locals_dict.get("r", self.globals_dict.get("r"))
        if result is not None:
            self.locals_dict["r"] = result
        return result

    # ------------------------------------------------------------------ #
    # 事件循环相关
    # ------------------------------------------------------------------ #

    # 用户代码的编译产物统一使用这些文件名（``_execute`` 用 ``<rpc>``，
    # ``_execute_awaitable`` 的 ``exec(str)`` 用 ``<string>``）。检查点中断
    # 只在这些帧里抛异常，绝不打断执行器自身或 asyncio 内部帧。
    _USER_CODE_FILENAMES = frozenset(("<rpc>", "<string>"))

    def _trace_hook(self, frame, event, arg):
        if event == "call":
            if frame.f_code.co_filename in self._USER_CODE_FILENAMES:
                return self._trace_hook
            return None
        if event == "line" and self._abort.is_set():
            self._abort.clear()
            raise KeyboardInterrupt(
                "interrupted by RPC #interrupt (trace checkpoint)")
        return self._trace_hook

    @contextlib.contextmanager
    def _checkpoint_guard(self):
        """同步执行线程的检查点中断（``trace_interrupt=True`` 时生效）。

        ``sys.settrace`` 是按线程生效的，外部线程无法给别的线程装 trace，
        所以必须在真正跑用户代码的那个线程入口安装；退出时恢复原 trace。
        """
        self._abort.clear()
        if not self.trace_interrupt:
            yield
            return
        previous = sys.gettrace()
        sys.settrace(self._trace_hook)
        try:
            yield
        finally:
            if sys.gettrace() is self._trace_hook:
                sys.settrace(previous)
            self._abort.clear()

    def _target_loop(self):
        """主 loop 可用则优先；否则用本执行器的常驻 loop（懒创建）。"""
        if self.main_loop is not None and self.main_loop.is_running():
            return self.main_loop
        return self._ensure_loop()

    def _task_factory(self, loop, coro, **kwargs):
        """登记所有由本执行器 loop 创建的任务。

        asyncio 只持有任务的弱引用，fire-and-forget（``create_task`` 后不再
        await）的任务可能被 GC 提前回收；这里保留强引用直到任务结束，同时
        把本轮执行创建的任务登记到 ``_run_tasks``，供 #interrupt 精确取消。
        """
        kwargs.pop("loop", None)
        task = asyncio.Task(coro, **kwargs)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        run_tasks = self._run_tasks
        if run_tasks is not None:
            # 只有"本轮 root 任务（创建时不在任何任务里）或本轮任务派生
            # 出来的子任务"才算本轮；历史遗留的后台任务再派生子任务时
            # 不会被下一次 #interrupt 误伤。
            creator = asyncio.current_task()
            if creator is None or creator in run_tasks:
                run_tasks.add(task)
        return task

    def _ensure_loop(self):
        loop = self._loop
        if loop is not None and loop.is_running():
            return loop
        with self._loop_lock:
            if self._loop is not None and self._loop.is_running():
                return self._loop
            loop = asyncio.new_event_loop()
            loop.set_task_factory(self._task_factory)
            ready = threading.Event()

            def _serve():
                # event loop 只在这个专用线程上绑定一次，线程内后续所有
                # get_event_loop() 都能稳定拿到它。
                asyncio.set_event_loop(loop)
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    self._finalize_loop(loop)

            thread = threading.Thread(target=_serve, name="rpc-loop", daemon=True)
            thread.start()
            ready.wait(5)
            self._loop, self._loop_thread = loop, thread
            return loop

    def _finalize_loop(self, loop):
        """loop 退出前收尾：取消并等待残留任务，关闭异步生成器。

        这是唯一允许"丢任务"的地方（进程/执行器关停），正常请求结束后
        用户的后台任务必须继续存活。
        """
        try:
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            traceback.print_exc()
        finally:
            loop.close()
            self._tasks.clear()

    def _run_coroutine(self, coroutine):
        loop = self._target_loop()

        # 死锁防护：调用线程正在运行目标 loop（例如从该 loop 的回调里再
        # 触发 execute）。此时 ``run_coroutine_threadsafe(...).result()``
        # 永远等不到结果，会静默占死一个执行线程。
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            coroutine.close()
            raise RuntimeError(
                "rpc executor would deadlock: 当前线程正在运行目标事件循环，"
                "不能同步等待投递到该 loop 的协程")

        holder = {}

        async def _managed():
            # 先暴露 root task 再进入用户协程：#interrupt 可以直接
            # Task.cancel() 它（main_loop 场景没有我们的 task factory，
            # 只能靠这个句柄）。
            holder["task"] = asyncio.current_task()
            return await coroutine

        run_tasks = set()
        self._run_tasks = run_tasks
        # 先 bind 再投递：否则在这两步之间收到的 #interrupt 会把异步任务
        # 当成同步代码，往阻塞在 future.result() 的 worker 线程注入 ctypes
        # 异常（对用户协程毫无作用）。这样即便协程还没开跑，取消请求也会
        # 在 loop 线程里按 holder["task"] 生效。
        self._bind_async_interrupt(loop, run_tasks, holder)
        try:
            future = asyncio.run_coroutine_threadsafe(_managed(), loop)
            with self._active_lock:
                if self._active is not None:
                    self._active["future"] = future
            return future.result()
        finally:
            self._unbind_async_interrupt()
            self._run_tasks = None


class _BoundedStdout(io.StringIO):
    """带上限的 stdout 缓冲：超过 ``max_chars`` 后丢弃后续输出。

    ``io.StringIO`` 没有上限，``while True: print(...)`` 会在 #interrupt /
    超时生效之前把进程内存打爆。这里 ``write`` 仍返回完整写入长度（print
    不报错，用户代码行为不变），但只保留前 ``max_chars`` 个字符，并把丢弃
    字符数记录下来，供调用方在 stdout 末尾标注截断。

    上限按 ``tell()``（已写到的最远位置）计算，即使代码对 sys.stdout
    ``seek`` 回写也不会突破内存上限。
    """

    def __init__(self, max_chars=RPC_STDOUT_MAX_CHARS):
        super().__init__()
        self.max_chars = max_chars
        self.truncated = False
        self.dropped_chars = 0

    def write(self, s):
        room = self.max_chars - super().tell()
        if room <= 0:
            self.truncated = True
            self.dropped_chars += len(s)
            return len(s)
        if len(s) <= room:
            return super().write(s)
        super().write(s[:room])
        self.truncated = True
        self.dropped_chars += len(s) - room
        return len(s)


class _redirect_stdout:
    def __init__(self, stream):
        self.stream = stream
        self.previous = None

    def __enter__(self):
        self.previous = sys.stdout
        sys.stdout = self.stream
        return self.stream

    def __exit__(self, exc_type, exc_value, traceback_info):
        sys.stdout = self.previous


def format_result(obj, width=120):
    if isinstance(obj, str):
        return obj
    try:
        from IPython.lib.pretty import pretty
        return pretty(obj, max_width=width)
    except ImportError:
        try:
            from pprint import pformat
            return pformat(obj, width=width)
        except Exception:
            return repr(obj)

import time
def stime(ms=0, format='%Y-%m-%d__%H.%M.%S', ms_splitor='__.'):
    """可读毫秒级时间戳。ms 传整数毫秒；不传则取当前 UTC 毫秒。"""
    if not ms:
        ms = utc_ms()
    elif isinstance(ms, float) and ms < 1e11:
        # 看起来是 time.time() 的秒级浮点，转成整数毫秒
        ms = round(ms * 1000)
    else:
        ms = int(ms)
    sec, milli = divmod(ms, 1000)
    
    if ms_splitor:ms_splitor=ms_splitor + f"{milli:03d}"
    return time.strftime(format, time.localtime(sec)) + ms_splitor

def utc_ms():
    """Return the current UTC Unix timestamp in integer milliseconds."""
    return time.time_ns() // 1_000_000
            

def http_import(url, save_to=''): # 定义核心导入函数
    import urllib.request, zipfile, io, sys, importlib, importlib.abc, importlib.machinery, os # 导入必要标准库
    if save_to and os.path.isdir(save_to): save_to = os.path.join(save_to, os.path.basename(url.split('?')[0].rstrip('/')) or 'module.py') # 若save_to为已存在文件夹则自动拼接URL文件名
    class HttpImporter(importlib.abc.MetaPathFinder, importlib.abc.Loader): # 继承标准查找与加载器接口实现自定义导入
        def __init__(self, url, save_to): self.url, self.save_to = url, save_to; self._fetch() # 保存参数并在初始化时拉取一次数据
        def _fetch(self): # 将网络请求与解析封装为方法，供初始化和reload触发
            self.data = None # 初始化数据容器
            if self.save_to and os.path.exists(self.save_to): # 遵循规则：如果有save_to且存在则直接读取
                with open(self.save_to, 'rb') as f: self.data = f.read() # 读取本地缓存
            else: # 否则发起网络请求
                with urllib.request.urlopen(self.url, timeout=30) as resp: self.data = resp.read() # 获取最新网络字节流
                if self.save_to: # 如果提供了保存路径则落盘
                    with open(self.save_to, 'wb') as f: f.write(self.data) # 写入本地
            self.is_zip, self.zf = False, None # 重置zip相关状态
            try: # 尝试按zip格式解析数据
                self.zf = zipfile.ZipFile(io.BytesIO(self.data)) # 将字节流载入内存zip结构
                self.is_zip, self.names = True, set(self.zf.namelist()) # 成功解析则标记状态并缓存文件列表
                roots = [n.split('/')[0] for n in self.names if not n.startswith('__') and ('/' in n or n.endswith('.py'))] # 提取包的根目录
                self.mod_name = roots[0].replace('.py', '') if roots else 'unknown' # 锁定主包名
            except Exception: # 解析zip失败则视为普通的单文件py代码
                self.names = set() # 单文件清空names集合
                self.mod_name = (os.path.basename(self.save_to) if self.save_to else self.url.split('?')[0].split('/')[-1]).replace('.py', '') # 从URL或文件路径直接提取模块名
        def find_spec(self, fullname, path=None, target=None): # 拦截Python的import机制
            if self.is_zip: # zip模式下的路径匹配逻辑
                if fullname.replace('.', '/') + '/__init__.py' in self.names: return importlib.machinery.ModuleSpec(fullname, self, is_package=True) # 匹配到包
                if fullname.replace('.', '/') + '.py' in self.names: return importlib.machinery.ModuleSpec(fullname, self) # 匹配到单文件模块
            elif fullname == self.mod_name: return importlib.machinery.ModuleSpec(fullname, self) # 单文件模式精确匹配全名
            return None # 规则不符交由其它加载器处理
        def create_module(self, spec): return None # 返回None以沿用Python默认的模块创建机制
        def exec_module(self, module): # 编译代码并注入到模块命名空间(reload时会重新调用)
            if getattr(module, '_http_loaded', False): self._fetch() # 【核心修复点】通过自定义标记判断，仅在被 importlib.reload() 显式触发时才重新拉取最新数据，避免初次加载发出两次请求
            fn = module.__name__ # 提取当前需要加载的完整模块名
            if self.is_zip: # 处理zip内的代码读取
                pkg_path = fn.replace('.', '/') + '/__init__.py' # 优先探测包初始化文件
                if pkg_path in self.names: source, module.__file__, module.__path__, module.__package__ = self.zf.read(pkg_path).decode('utf-8'), f"<zip://{pkg_path}>", [f"<zip://{fn.replace('.','/')}>"], fn # 注入包特有元数据
                else: source, module.__file__, module.__package__ = self.zf.read(fn.replace('.', '/') + '.py').decode('utf-8'), f"<zip://{fn.replace('.', '/')}.py>", fn.rpartition('.')[0] # 注入单文件特有元数据
            else: source, module.__file__, module.__package__ = self.data.decode('utf-8'), f"<http://{fn}.py>", fn.rpartition('.')[0] # 单文件模式直接解码最新内存数据
            module.__loader__ = self # 绑定当前加载器以完美支持 importlib.reload()
            exec(compile(source, module.__file__, 'exec'), module.__dict__) # 编译最新代码并覆盖执行到模块字典
            module._http_loaded = True # 标记该模块已完成初始加载，后续若再次进入此函数必然是 reload 行为
    importer = HttpImporter(url, save_to) # 实例化定制加载器对象
    sys.meta_path = [m for m in sys.meta_path if type(m).__name__ != 'HttpImporter'] # 清除历史自定义加载器防止重复堆叠引发异常
    sys.meta_path.insert(0, importer) # 将新加载器置于最高优先级以接管目标模块
    importlib.invalidate_caches() # 强制刷新Python导入缓存
    for name in list(sys.modules): # 遍历系统已加载模块
        if name == importer.mod_name or name.startswith(importer.mod_name + '.'): del sys.modules[name] # 剔除旧模块及子模块以确保首次能全新加载
    return importlib.import_module(importer.mod_name) # 返回最终动态导入的顶级模块实例