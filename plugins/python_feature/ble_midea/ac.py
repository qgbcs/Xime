# @pkg 模块：空调业务帧：状态模型、控制/属性帧构造与解析
from .base import _hex, secrets  # @pkg
# @pkg 分隔线（组装时整行剔除）
# ============================================================ 空调业务帧

MODE_AUTO, MODE_COOL, MODE_DRY, MODE_HEAT, MODE_FAN, MODE_SMART_DRY = 1, 2, 3, 4, 5, 6
WIND_LOW, WIND_MID, WIND_HIGH, WIND_FULL, WIND_AUTO = 40, 60, 80, 100, 102

MODE_NAMES = {MODE_AUTO: "auto", MODE_COOL: "cool", MODE_DRY: "dry",
              MODE_HEAT: "heat", MODE_FAN: "fan", MODE_SMART_DRY: "smart_dry"}
WIND_NAMES = {WIND_LOW: "low", WIND_MID: "mid", WIND_HIGH: "high",
              WIND_FULL: "full", WIND_AUTO: "auto"}
MODE_BY_NAME = {value: key for key, value in MODE_NAMES.items()}
WIND_BY_NAME = {value: key for key, value in WIND_NAMES.items()}

MODE_LABELS = {"auto": "自动", "cool": "制冷", "dry": "除湿",
               "heat": "制热", "fan": "送风", "smart_dry": "智干燥"}
WIND_LABELS = {"low": "低", "mid": "中", "high": "高", "full": "强劲", "auto": "自动"}

# 温度曲线文本：每 4 位一段，前两位是温度或特殊状态，后两位是该段分钟数
CURVE_OFF = 88   # 关机（后续温度段会重新开机，模式保持不变）
CURVE_FAN = 77   # 纯吹风（后续温度段恢复原模式）
CURVE_TEMP_MIN, CURVE_TEMP_MAX = 16, 30
CURVE_MIN_MIN, CURVE_MAX_MIN = 1, 99


def _normalize_curve_temp(value):
    try:
        number = float(value)
    except Exception:
        return None
    if abs(number - CURVE_OFF) < 1e-6:
        return CURVE_OFF
    if abs(number - CURVE_FAN) < 1e-6:
        return CURVE_FAN
    if number < CURVE_TEMP_MIN or number > CURVE_TEMP_MAX:
        return None
    doubled = int(number * 2.0 + 0.5)
    if abs(number * 2.0 - doubled) > 1e-6:
        return None
    snapped = doubled / 2.0
    if abs(snapped - round(snapped)) < 1e-6:
        return int(round(snapped))
    return snapped


def parse_curve_text(text):
    """解析温度曲线文本，返回 (segments, error)。

    每段支持两种写法：
      - 整数温度/特殊状态：4 位，如 2701（27℃ 1 分钟）、8801（关机 1 分钟）
      - 带 0.5℃ 小数：如 28.5_99（28.5℃ 99 分钟）
    段之间空格可选；分钟数 1-99；解析失败返回 (None, 错误说明)。
    """
    raw = str(text or "")
    pos = 0
    length = len(raw)
    segments = []
    while pos < length:
        while pos < length and raw[pos].isspace():
            pos += 1
        if pos >= length:
            break
        piece = raw[pos:pos + 7]
        if (len(piece) == 7 and piece[0:2].isdigit() and piece[2] == "."
                and piece[3].isdigit() and piece[4] == "_" and piece[5:7].isdigit()):
            temp_token = piece[:4]
            minutes = int(piece[5:7])
            pos += 7
        elif pos + 4 <= length and raw[pos:pos + 4].isdigit():
            piece = raw[pos:pos + 4]
            temp_token = piece[:2]
            minutes = int(piece[2:4])
            pos += 4
        else:
            return None, "第 %d 段格式错误，应为 2801 或 28.5_99" % (len(segments) + 1)
        temp = _normalize_curve_temp(temp_token)
        if temp is None:
            return None, "第 %d 段温度只能是 16-30（0.5 步进）或 77/88" % (len(segments) + 1)
        if minutes < CURVE_MIN_MIN or minutes > CURVE_MAX_MIN:
            return None, "第 %d 段分钟数需在 1-99" % (len(segments) + 1)
        segments.append([temp, minutes])
    if not segments:
        return None, "曲线为空"
    return segments, ""


def format_curve_text(segments):
    """把曲线段列表格式化成 '2805 28.5_99 2630' 这样的文本。"""
    parts = []
    for item in segments or []:
        try:
            temp = _normalize_curve_temp(item[0])
            minutes = int(item[1])
        except Exception:
            continue
        if temp is None:
            continue
        temp_float = float(temp)
        if abs(temp_float - round(temp_float)) < 1e-6:
            parts.append("%02d%02d" % (int(round(temp_float)), minutes))
        else:
            parts.append("%.1f_%02d" % (temp_float, minutes))
    return " ".join(parts)


def clear_timing_fields(state):
    """清空控制帧里的定时字段：定时/曲线帧只生效一次，后续帧不能再带着旧定时重发。"""
    state.timing_type = 0
    state.timing_is_valid = 0
    state.timing_on_switch = 0
    state.timing_off_switch = 0
    state.timing_on_minute = 0
    state.timing_off_minute = 0

# 美居 app 的功能开关：属性帧（0xB0 单个属性块）与 0x40 控制帧两套下发方式。
# 属性 id 与 lua 插件 ac22040057.dec.lua 的 jsonToData 分支一致。
PROP_FEATURES = {
    "against_cool": (0x42, 0x00),        # 防直吹，值 0-3
    "auto_against_cool": (0x26, 0x02),   # 自动防直吹，0/1
    "no_wind_sense": (0x18, 0x00),       # 无风感，0/1
    "prevent_super_cool": (0x49, 0x00),  # 防过冷，0/1（数据固定 5 字节）
    "self_clean": (0x39, 0x00),          # 自清洁，0/1
}

FRAME_FEATURES = {
    "sleep": "cosy_sleep_mode",      # 舒睡：frame[18] bit0-1
    "turbo": "strong",               # 强劲：frame[18] bit5
    "power_save": "power_save",      # 省电：frame[18] bit3
    "eco": "eco_func",               # 节能：frame[19] bit7
    "elec_heat": "elec_heat",        # 电辅热：frame[19] bit3
    "natural_wind": "natural_wind",  # 自然风：frame[27] bit6
    "buzzer": "btn_sound",           # 蜂鸣：frame[11] bit6
}

FEATURE_ORDER = ("against_cool", "auto_against_cool", "no_wind_sense", "prevent_super_cool",
                 "self_clean", "sleep", "turbo", "eco", "elec_heat", "natural_wind",
                 "buzzer", "power_save")

FEATURE_LABELS = {
    "against_cool": "防直吹", "auto_against_cool": "自动防直吹", "no_wind_sense": "无风感",
    "prevent_super_cool": "防过冷", "self_clean": "自清洁", "sleep": "舒睡",
    "turbo": "强劲", "eco": "节能", "elec_heat": "电辅热", "natural_wind": "自然风",
    "buzzer": "蜂鸣", "power_save": "省电",
}

_CRC8854 = (
    0, 94, 188, 226, 97, 63, 221, 131, 194, 156, 126, 32, 163, 253, 31, 65,
    157, 195, 33, 127, 252, 162, 64, 30, 95, 1, 227, 189, 62, 96, 130, 220,
    35, 125, 159, 193, 66, 28, 254, 160, 225, 191, 93, 3, 128, 222, 60, 98,
    190, 224, 2, 92, 223, 129, 99, 61, 124, 34, 192, 158, 29, 67, 161, 255,
    70, 24, 250, 164, 39, 121, 155, 197, 132, 218, 56, 102, 229, 187, 89, 7,
    219, 133, 103, 57, 186, 228, 6, 88, 25, 71, 165, 251, 120, 38, 196, 154,
    101, 59, 217, 135, 4, 90, 184, 230, 167, 249, 27, 69, 198, 152, 122, 36,
    248, 166, 68, 26, 153, 199, 37, 123, 58, 100, 134, 216, 91, 5, 231, 185,
    140, 210, 48, 110, 237, 179, 81, 15, 78, 16, 242, 172, 47, 113, 147, 205,
    17, 79, 173, 243, 112, 46, 204, 146, 211, 141, 111, 49, 178, 236, 14, 80,
    175, 241, 19, 77, 206, 144, 114, 44, 109, 51, 209, 143, 12, 82, 176, 238,
    50, 108, 142, 208, 83, 13, 239, 177, 240, 174, 76, 18, 145, 207, 45, 115,
    202, 148, 118, 40, 171, 245, 23, 73, 8, 86, 180, 234, 105, 55, 213, 139,
    87, 9, 235, 181, 54, 104, 138, 212, 149, 203, 41, 119, 244, 170, 72, 22,
    233, 183, 85, 11, 136, 214, 52, 106, 43, 117, 151, 201, 74, 20, 246, 168,
    116, 42, 200, 150, 21, 75, 169, 247, 182, 232, 10, 84, 215, 137, 107, 53,
)


def _make_sum(data, count):
    return (255 - sum(data[:count]) + 1) & 0xFF


def _crc8854(data, count):
    value = 0
    for index in range(count):
        value = _CRC8854[value ^ data[index]]
    return value


class ACState:
    """控制帧编码所需状态，默认值与 Go 的 NewACState 一致。"""

    def __init__(self):
        self.run_status = 0
        self.control_source = 1
        self.i_mode = 0
        self.child_sleep_mode = 0
        self.timing_type = 0
        self.quick_chk_sts = 0
        self.btn_sound = 1
        self.mode = MODE_COOL
        self.temp_set = 26.0
        self.temp_mode_switch = 0
        self.wind_speed = WIND_AUTO
        self.timing_is_valid = 0
        self.timing_on_switch = 0
        self.timing_off_switch = 0
        self.timing_on_minute = 0
        self.timing_off_minute = 0
        self.cosy_wind = 0
        self.left_up_down = 0
        self.right_up_down = 0
        self.left_left_right = 0
        self.right_left_right = 0
        self.cosy_sleep_mode = 0
        self.alm_sleep = 0
        self.power_save = 0
        self.farce_wind = 0
        self.strong = 0
        self.energy_save = 0
        self.body_sense = 0
        self.wisdom_eye = 0
        self.chg_of_air = 0
        self.diy_func = 0
        self.elec_heat = 0
        self.elec_heat_forced = 0
        self.clean_up_func = 0
        self.eco_func = 0
        self.sleep_func_state = 0
        self.tubro_func_state = 0
        self.against_cool = 0
        self.night_light = 0
        self.pmv = 0
        self.dust_flow = 0
        self.clean_fan_run_time = 0
        self.sleep_temps = [26.0] * 10
        self.comfort_sleep_time = 10
        self.natural_wind = 0
        self.temp_set2 = 26.0
        self.humidity = 0
        self.down_wind = 0
        self.cseco = 0
        self.order = 1


def _round_half(value):
    return int(value + 0.5) if value >= 0 else -int(-value + 0.5)


def _check_temp(value):
    temp = _round_half(value)
    return 17 if temp < 17 else (30 if temp > 30 else temp)


def build_control_frame(state):
    """控制帧：opcode 0x40，37 字节。"""
    frame = bytearray(37)
    frame[0] = 0xAA
    frame[2] = 0xAC
    frame[8] = 2
    frame[9] = 2
    frame[10] = 64
    state.control_source = 1
    frame[11] = (((state.btn_sound & 1) << 6) | ((state.quick_chk_sts & 1) << 5) |
                 ((state.timing_type & 1) << 4) | ((state.child_sleep_mode & 1) << 3) |
                 ((state.i_mode & 1) << 2) | ((state.control_source & 1) << 1) |
                 (state.run_status & 1))
    frame[12] = (state.mode & 7) << 5
    tenth = _round_half(10 * state.temp_set)
    if 160 <= tenth <= 300:
        frame[12] |= (tenth // 10 - 16) & 15
    if tenth % 10 == 5:
        frame[12] |= 16
    elif tenth % 10 != 0:
        raise ValueError("温度只能是 0.5 的整数倍: %s" % state.temp_set)
    frame[13] = ((state.timing_is_valid & 1) << 7) | (state.wind_speed & 127)
    if state.timing_type == 1:
        frame[14] = (state.timing_on_switch << 7) | (state.timing_on_hour << 2) | (state.timing_on_minute // 15)
        frame[15] = (state.timing_off_switch << 7) | (state.timing_off_hour << 2) | (3 & state.timing_off_minute)
        frame[16] = ((state.timing_on_minute % 15) << 4) | (state.timing_off_minute % 15)
    else:
        # 相对分钟模式：14/15 字节 = 开关位 + (小时*4+步长)，步长 15 分钟一档；
        # 16 字节高/低半字节分别是“开/关”的分钟余数（15-余数，15 表示 0 分钟）。
        on_minutes = state.timing_on_minute if state.timing_on_switch == 1 else 0
        off_minutes = state.timing_off_minute if state.timing_off_switch == 1 else 0
        if on_minutes > 0:
            frame[14] = 128 | ((on_minutes // 15) & 127)
        else:
            frame[14] = 127
        if off_minutes > 0:
            frame[15] = 128 | ((off_minutes // 15) & 127)
        else:
            frame[15] = 127
        frame[16] = (((15 - on_minutes % 15) & 15) << 4) | ((15 - off_minutes % 15) & 15)
    if state.cosy_wind == 0:
        frame[17] = 48 | ((state.right_left_right & 1) << 0) | ((state.left_left_right & 1) << 1) \
            | ((state.right_up_down & 1) << 2) | ((state.left_up_down & 1) << 3)
    elif state.cosy_wind < 10:
        frame[17] = state.cosy_wind + 16
    else:
        frame[17] = state.cosy_wind + 22
    frame[18] = ((3 & state.cosy_sleep_mode) | (state.alm_sleep << 2) | (state.power_save << 3) |
                 (state.farce_wind << 4) | (state.strong << 5) | (state.energy_save << 6) |
                 (state.body_sense << 7))
    state.chg_comfort_sleep = 1 if state.cosy_sleep_mode > 0 else 0
    frame[19] = ((state.wisdom_eye << 0) | (state.chg_of_air << 1) | (state.diy_func << 2) |
                 (state.elec_heat << 3) | (state.elec_heat_forced << 4) | (state.clean_up_func << 5) |
                 (state.chg_comfort_sleep << 6) | (state.eco_func << 7))
    frame[20] = ((state.sleep_func_state << 0) | (state.tubro_func_state << 1) |
                 (state.temp_mode_switch << 2) | (state.against_cool << 3) |
                 (state.night_light << 4) | (state.pmv << 5) | (state.dust_flow << 6) |
                 (state.clean_fan_run_time << 7))
    for index in range(5):
        low = _check_temp(state.sleep_temps[index * 2]) - 17
        high = _check_temp(state.sleep_temps[index * 2 + 1]) - 17
        frame[21 + index] = low | (high << 4)
    frame[26] = 0
    for index in range(8):
        if _round_half(10 * state.sleep_temps[index]) % 10 == 5:
            frame[26] |= 1 << index
    frame[27] = 0
    if _round_half(10 * state.sleep_temps[8]) % 10 == 5:
        frame[27] |= 16
    if _round_half(10 * state.sleep_temps[9]) % 10 == 5:
        frame[27] |= 32
    frame[27] |= 15 & state.comfort_sleep_time
    frame[27] |= (8 & state.pmv) << 4
    frame[27] |= (1 & state.natural_wind) << 6
    frame[28] = (7 & state.pmv) << 5
    tenth2 = _round_half(10 * state.temp_set2 + 0.5)
    frame[28] |= (tenth2 // 10 - 12) & 31
    frame[29] = (127 & state.humidity) + 128
    frame[30] = (1 & state.down_wind) << 7
    frame[31] = 0
    frame[32] = state.cseco & 0xFF
    frame[33] = 0
    frame[34] = state.order & 0xFF
    frame[35] = _crc8854(frame[10:], 25)
    frame[1] = 36
    frame[36] = _make_sum(frame[1:], 35)
    return bytes(frame)


def build_property_frame(blocks, order=1):
    """0xB0 属性控制帧：只带指定属性块（固定风向角度用 0x79/0x7A 块）。

    帧尾是 序号 + CRC8（CRC 只覆盖到序号之前，与 lua 插件 crc8_854(body, 0, cursor) 一致），
    外层再做一次 makeSum。
    """
    body = bytearray()
    body.append(0xB0)
    body.append(len(blocks) & 0xFF)
    for block in blocks:
        body.extend(bytearray(block))
    body.append(order & 0xFF)
    body.append(_crc8854(body, len(body)))
    total = len(body) + 12
    frame = bytearray(total)
    frame[0] = 0xAA
    frame[1] = len(body) + 11
    frame[2] = 0xAC
    frame[8] = 2
    frame[9] = 2
    frame[10:10 + len(body)] = body
    frame[total - 1] = _make_sum(frame[1:], total - 2)
    return bytes(frame)


# 固定风向角度只有 5 个档位：美居面板（T0xAC_22040057/weex.js 的 standardUDangle/
# standardLRangle）就是“1段/2段/3段/4段/5段”对应 1/25/50/75/100，回读值也按这 5 个值比较。
ANGLE_STEPS = (1, 25, 50, 75, 100)


def snap_angle(value):
    """把任意值吸附到设备支持的 5 档固定角度。

    设备对其它值（实测 40 之类）也会存进属性、0xB1 也能读回，但导风板不动，
    所以下发前统一吸附到最近的档位。
    """
    try:
        number = int(value or 0)
    except Exception:
        number = 0
    return min(ANGLE_STEPS, key=lambda step: abs(step - number))


def build_angle_payload(kind, value=0, order=1):
    """固定风向角度下发帧：UD 用 0x09 块，LR 用 0x0A 块，数据为单个档位值。

    对应 lua 插件 jsonToData 的 wind_swing_ud_angle / wind_swing_lr_angle 分支：
    属性块 = [id, 0x00, 0x01, 档位]，档位只认 1/25/50/75/100（见 snap_angle）。
    """
    block_id = 0x0A if str(kind or "").lower() == "lr" else 0x09
    block = [block_id, 0x00, 0x01, snap_angle(value)]
    return build_property_frame([block], order)


def build_prop_payload(ident, sub, value, order=1):
    """单个属性块的控制帧（0xB0）：防直吹 0x42 / 无风感 0x18 / 自清洁 0x39 等。

    0x49（防过冷）在 lua 里固定 5 字节数据 [值, 0xFF, 0xFF, 0xFF, 0xFF]，其余属性 1 字节。
    """
    ident = int(ident) & 0xFF
    if ident == 0x49:
        data = [int(value) & 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]
    else:
        data = [int(value) & 0xFF]
    block = [ident, int(sub) & 0xFF, len(data)] + data
    return build_property_frame([block], order)


# 固定风向角度相关属性 id：0x09/0x0A 为单个固定角度，0x79/0x7A 为上限/下限/记忆
ANGLE_QUERY_PROPS = ((0x79, 0x00), (0x7A, 0x00), (0x09, 0x00), (0x0A, 0x00))

# 连通后逐个查询的属性：固定风向角度 + 防直吹等开关当前值（0xB1 一次只带一个）
FEATURE_QUERY_PROPS = ((0x42, 0x00), (0x18, 0x00), (0x26, 0x02), (0x39, 0x00),
                       (0x49, 0x00))
QUERY_PROPS = ANGLE_QUERY_PROPS + FEATURE_QUERY_PROPS


def build_property_query(props=None, order=None):
    """0xB1 属性查询帧：body = B1 | N | (id,sub)*N | seq | crc，外层 cType=0x03。

    与 lua 插件 jsonToData 的 query 分支一致：seq 取 1-254，CRC8 只覆盖到 seq 之前，
    外层再做一次 makeSum。设备只用这个帧回固定风向角度，0xC0 固定状态帧里没有角度。
    """
    props = list(ANGLE_QUERY_PROPS if props is None else props)
    if order is None:
        order = secrets.randbelow(254) + 1
    body = bytearray()
    body.append(0xB1)
    body.append(len(props) & 0xFF)
    for ident, sub in props:
        body.append(int(ident) & 0xFF)
        body.append(int(sub) & 0xFF)
    body.append(int(order) & 0xFF)
    body.append(_crc8854(body, len(body)))
    total = len(body) + 12
    frame = bytearray(total)
    frame[0] = 0xAA
    frame[1] = len(body) + 11
    frame[2] = 0xAC
    frame[8] = 2
    frame[9] = 3
    frame[10:10 + len(body)] = body
    frame[total - 1] = _make_sum(frame[1:], total - 2)
    return bytes(frame)


def parse_property_reply(frame):
    """解析 0xB1 属性回包，返回 {"ud": {...}, "lr": {...}}。

    回包 body（去掉 10 字节帧头）= B1 | N | (id, sub, len_hi, len_lo, data*len)*N | seq | crc | sum，
    与请求帧不同，长度字段是 2 字节大端；长度 0 表示该机型没有这个属性。
    """
    angles = {}
    body = frame[10:] if len(frame) > 10 else b""
    if len(body) < 4 or body[0] != 0xB1:
        return angles
    count = body[1]
    cursor = 2
    for _ in range(count):
        if cursor + 4 > len(body):
            break
        ident = body[cursor]
        sub = body[cursor + 1]
        length = (body[cursor + 2] << 8) | body[cursor + 3]
        data = body[cursor + 4:cursor + 4 + length]
        cursor += 4 + length
        if sub != 0:
            continue
        if not data:
            if ident in (0x79, 0x7A):
                key = "ud" if ident == 0x79 else "lr"
                angles.setdefault(key, {})["range_missing"] = True
            continue
        if ident in (0x79, 0x7A) and length >= 3:
            key = "ud" if ident == 0x79 else "lr"
            angles.setdefault(key, {}).update({
                "up": int(data[0]), "down": int(data[1]), "remember": int(data[2])})
        elif ident in (0x09, 0x0A):
            key = "ud" if ident == 0x09 else "lr"
            angles.setdefault(key, {})["cur"] = int(data[0])
    return angles


def parse_property_values(frame):
    """解析 0xB1 回包里的所有属性块，返回 {(id, sub): [data...]}。

    块结构 = [id, sub, len_hi, len_lo, data*len]；data 为空表示该机型不支持此属性。
    与 parse_property_reply 的区别：这里不做角度语义解释，供防直吹等属性开关回显用。
    """
    values = {}
    body = frame[10:] if len(frame) > 10 else b""
    if len(body) < 4 or body[0] != 0xB1:
        return values
    count = body[1]
    cursor = 2
    for _ in range(count):
        if cursor + 4 > len(body):
            break
        ident = body[cursor]
        sub = body[cursor + 1]
        length = (body[cursor + 2] << 8) | body[cursor + 3]
        data = body[cursor + 4:cursor + 4 + length]
        cursor += 4 + length
        values[(ident, sub)] = list(data)
    return values


def parse_angle_blocks(frame):
    """从业务帧里扫角度属性块，返回 {"ud": {...}, "lr": {...}}（扫不到就是空字典）。

    块结构统一为 [id, sub, len, data...]：
    - 0x79/0x7A：len=3，data=[上限, 下限, 记忆]（固定风向角度范围）
    - 0x09/0x0A：len=1，data=[角度]（当前固定角度）
    """
    angles = {}
    body = frame[10:] if len(frame) > 10 else b""
    for block_id, key in ((0x79, "ud"), (0x7A, "lr")):
        for index in range(2, max(2, len(body) - 5)):
            if body[index] != block_id or body[index + 1] != 0 or body[index + 2] != 3:
                continue
            angles.setdefault(key, {})
            angles[key].update({"up": int(body[index + 3]), "down": int(body[index + 4]),
                                "remember": int(body[index + 5])})
            break
    for block_id, key in ((0x09, "ud"), (0x0A, "lr")):
        for index in range(2, max(2, len(body) - 3)):
            if body[index] != block_id or body[index + 1] != 0 or body[index + 2] != 1:
                continue
            angles.setdefault(key, {})
            angles[key]["cur"] = int(body[index + 3])
            break
    return angles


def build_query_frame(order, sound=0):
    """查询帧：opcode 0x41，24 字节。"""
    frame = bytearray(24)
    frame[0] = 0xAA
    frame[1] = 23
    frame[2] = 0xAC
    frame[8] = 0
    frame[9] = 3
    frame[10] = 65
    frame[11] = ((sound & 1) << 6) | 33
    frame[12] = 0
    frame[13] = 255
    frame[14] = 3
    frame[15] = 255
    frame[16] = 0
    frame[17] = 2
    frame[18] = 0
    frame[19] = 0
    frame[20] = 0
    frame[21] = order & 0xFF
    frame[22] = _crc8854(frame[10:], 12)
    frame[23] = _make_sum(frame[1:], 22)
    return bytes(frame)


def build_screen_toggle(order=1, buzzer_on=True):
    """屏显（整机 LED 显示）切换帧，36 字节。

    来源：美居插件 ac22040057 反编译 lua 的 jsonToData 里 KEY_SCREEN_DISPLAY 分支：
    body 固定 [41 C1 00 FF 02 FF 02 02 ... random crc]，蜂鸣关时第二字节改 0x81。
    帧内容与“开/关”无关（设备只认“切换”），所以要确定当前状态只能回读 0xC0 的
    body[14] 高 3 位（0x07 = 熄屏，其余 = 亮屏）。
    """
    body = bytearray(25)
    body[0] = 0x41
    body[1] = 0xC1 if buzzer_on else 0x81
    body[3] = 0xFF
    body[4] = 0x02
    body[5] = 0xFF
    body[6] = 0x02
    body[7] = 0x02
    body[23] = int(order or 1) & 0xFF
    body[24] = _crc8854(body, 23)
    frame = bytearray(36)
    frame[0] = 0xAA
    frame[1] = 35
    frame[2] = 0xAC
    frame[8] = 0
    frame[9] = 3
    frame[10:35] = body
    frame[35] = _make_sum(frame[1:], 34)
    return bytes(frame)


def parse_status_frame(frame):
    """解析 0xC0 状态回包（对应 Go 的 ParseStatusFrame）。"""
    if not frame or frame[0] != 0xAA:
        raise ValueError("not an appliance frame")
    total = frame[1] + 1
    if _make_sum(frame[1:], total - 1) != 0:
        raise ValueError("checksum fail")
    if frame[10] != 0xC0:
        raise ValueError("非 0xC0 状态帧, opcode=%#x" % frame[10])
    body = frame[10:]

    def at(index):
        """越界读 0：设备回了短帧也不能抛异常。"""
        return body[index] if index < len(body) else 0

    status = {"raw": _hex(frame)}
    status["fault"] = 1 if 128 & at(1) else 0
    status["power"] = 1 if 1 & at(1) else 0
    status["mode"] = (224 & at(2)) >> 5
    status["mode_name"] = MODE_NAMES.get(status["mode"], str(status["mode"]))
    temp = float(16 + (15 & at(2)))
    if 16 & at(2):
        temp += 0.5
    status["temp_set"] = temp
    status["wind_speed"] = at(3)
    status["wind_name"] = WIND_NAMES.get(at(3), str(at(3)))
    status["swing_lr"] = 0
    status["swing_ud"] = 0
    status["wind_lr"] = 0
    status["wind_ud"] = 0
    if (240 & at(7)) == 48:
        # S[7] 低 4 位：bit0-1 左右导风板代码，bit2-3 上下导风板代码，3=摆动
        status["wind_lr"] = at(7) & 0x03
        status["wind_ud"] = (at(7) >> 2) & 0x03
        status["swing_lr"] = 1 if status["wind_lr"] else 0
        status["swing_ud"] = 1 if status["wind_ud"] else 0
    status["strong"] = 1 if 32 & at(8) else 0
    status["elec_heat"] = 1 if 8 & at(9) else 0
    status["eco"] = 1 if 16 & at(9) else 0
    # 与 0x40 控制帧同源的状态位（对照 lua binToModel）：S[8] 舒睡/省电、S[9] 自然风、
    # S[10] 防直吹。位定义来自插件，机型不支持时设备不会置位，只影响开关回显。
    status["sleep"] = at(8) & 0x03
    status["power_save"] = 1 if 8 & at(8) else 0
    status["natural_wind"] = 1 if 2 & at(9) else 0
    status["comfort_sleep"] = 1 if 64 & at(9) else 0
    status["against_cool"] = 1 if 32 & at(10) else 0
    # 室内/室外温度：S[11]/S[12] 为偏移后的半度值，S[15] 为小数位；无效值给 None
    status["temp_in"] = None
    status["temp_out"] = None
    if 30 <= at(11) <= 130:
        tin = float(int((at(11) - 50) / 2))
        tin = tin - 0.1 * (at(15) & 15) if tin < 0 else tin + 0.1 * (at(15) & 15)
        status["temp_in"] = round(tin, 1)
    if 30 <= at(12) <= 130:
        tout = (at(12) - 50) / 2.0 + 0.1 * ((at(15) >> 4) & 15)
        status["temp_out"] = round(tout, 1)
    status["temp_set2"] = float(12 + (31 & at(13)))
    if 16 & at(2):
        status["temp_set2"] += 0.5
    status["screen"] = (112 & at(14)) >> 4
    status["err_code"] = at(16)
    return status


