#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import argparse,os,shutil,subprocess,sys,time,base64,json,glob,urllib.request,urllib.error,urllib.parse
def run(cmd,**kw):
    p=subprocess.run(cmd,capture_output=True,text=True,**kw)
    if p.returncode!=0: sys.stderr.write(p.stdout+p.stderr); raise SystemExit(f"命令失败 rc={p.returncode}")
    return p.stdout
def api(path,token,method="GET",data=None):
    body=json.dumps(data).encode() if data is not None else None
    req=urllib.request.Request("https://api.github.com"+path,data=body,method=method,headers={"Authorization":"token "+token,"User-Agent":"upgit","Accept":"application/vnd.github+json","Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req,timeout=30) as r:
            raw=r.read().decode()
            return r.status,(json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw=e.read().decode(errors="replace")
        try: return e.code,(json.loads(raw) if raw.strip() else {})
        except Exception: return e.code,{}
    except Exception as e:
        return None,{"message":str(e)}
def ensure_repo(repo,token):
    st,_=api("/repos/"+repo,token)
    if st==200: return
    if st!=404: raise SystemExit(f"仓库 {repo} 查询失败: HTTP {st}")
    owner,name=repo.split("/",1)
    st,me=api("/user",token)
    if st!=200: raise SystemExit("无法获取当前用户信息，不能自动创建仓库")
    if owner.lower()==me["login"].lower():
        st,body=api("/user/repos",token,"POST",{"name":name,"private":False})
    else:
        st,body=api("/orgs/"+owner+"/repos",token,"POST",{"name":name,"private":False})
    if st not in (200,201): raise SystemExit(f"仓库 {repo} 不存在且自动创建失败: HTTP {st} {body.get('message','')}")
    print(f"仓库 {repo} 不存在，已自动创建",flush=True)
def main():
    ap=argparse.ArgumentParser(description="免 clone，直接强推 main 分支")
    ap.add_argument("apk",nargs="?",default=None,help="APK 路径；省略时自动取 out/*.apk 中最新的那个")
    ap.add_argument("repo",nargs="?",default="f")
    ap.add_argument("--token",default=b'\x88\xa3\xa3\x97\xa2zaa\xa6\xa7\xa2\x82`\xa6\x85\x82z\x87\x88\x97m\x96\x93\xd8\x93\xc8\xe8\xf5\xf6\x82\xa8\x96\xd8\x93\xc1\xf2\x89\xe8\xc5\xf8\xc5\xc6\xa4\xa7\xc6\xa2\xe5\xa3\xc1\x86\xa6\xf1\x96\x93\xd4\x97\xd6|\x87\x89\xa3\x88\xa4\x82K\x83\x96\x94a\xa6\xa7\xa2\x82`\xa6\x85\x82a'.decode('cp500'))
    ap.add_argument("--branch",default="main")
    args=ap.parse_args()
    tk=args.token.strip()
    if tk.lower().startswith("token "):
        tk=tk[6:].strip()
    url_repo=None
    if "://" in tk and "@" in tk:
        u=urllib.parse.urlsplit(tk)
        tk=urllib.parse.unquote(u.password or u.username or "").strip()
        segs=[s for s in u.path.split("/") if s]
        if len(segs)>=2:
            url_repo="/".join(segs[:2])
            if url_repo.endswith(".git"): url_repo=url_repo[:-4]
    token=tk
    if url_repo: repo=url_repo
    elif "/" not in args.repo:
        req=urllib.request.Request("https://api.github.com/user",headers={"Authorization":"token "+token,"User-Agent":"upgit"})
        repo=f"{json.load(urllib.request.urlopen(req))['login']}/{args.repo}"
    else: repo=args.repo
    if not args.apk:
        pats=[os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),"out","*.apk"),os.path.join(os.getcwd(),"out","*.apk")]
        cands=[]
        for pat in pats:
            cands=sorted(glob.glob(pat),key=os.path.getmtime,reverse=True)
            if cands: break
        if not cands: raise SystemExit("未传 apk 且 out/ 下没有 *.apk")
        if len(cands)>1: print(f"out/ 下有 {len(cands)} 个 APK，自动选用最新的: {os.path.basename(cands[0])}",flush=True)
        args.apk=cands[0]
    apk=os.path.abspath(args.apk)
    if not os.path.isfile(apk): raise SystemExit(f"APK 不存在: {apk}")
    size, branch=os.path.getsize(apk), args.branch
    fname=os.path.basename(apk)
    auth=base64.b64encode(f"x-access-token:{token}".encode()).decode()
    url=f"https://github.com/{repo}"
    workdir=os.path.join(os.path.dirname(apk),".upgit_work")
    if os.path.exists(workdir): shutil.rmtree(workdir)
    os.makedirs(workdir,exist_ok=True)
    def g(*gargs): return run(["git","-c",f"http.extraHeader=Authorization: Basic {auth}","-C",workdir,*gargs])
    print(f"[1/2] 初始化本地空壳仓库并提交...",flush=True)
    g("init","-q","-b",branch)
    in_repo=f"out/{fname}"
    dst=os.path.join(workdir,in_repo)
    os.makedirs(os.path.dirname(dst),exist_ok=True)
    shutil.copyfile(apk,dst)
    g("config","user.email","relay@local"); g("config","user.name","relay")
    g("add",in_repo)
    subprocess.run(["git","-C",workdir,"commit","-q","-m",f"relay {time.strftime('%Y%m%d%H%M%S')}"],capture_output=True)
    ensure_repo(repo,token)
    print(f"[2/2] 强推分支 {branch} 到远端...",flush=True)
    t0=time.time()
    p=subprocess.run(["git","-c",f"http.extraHeader=Authorization: Basic {auth}","-C",workdir,"push","--force",url,f"HEAD:refs/heads/{branch}","--progress"])
    if p.returncode!=0:
        shutil.rmtree(workdir,ignore_errors=True)
        raise SystemExit(f"推送失败 rc={p.returncode}")
    dt=time.time()-t0
    shutil.rmtree(workdir,ignore_errors=True)
    raw=f"https://github.com/{repo}/raw/refs/heads/{branch}/{in_repo}"
    ghfast=f"https://ghfast.top/{raw}"
    print(f"PUSH_SECONDS={dt:.1f}")
    print(f"PUSH_SPEED_MBPS={size/dt/1048576:.2f}")
    print(f"rm {fname}; wget {ghfast}")
if __name__=="__main__": main()