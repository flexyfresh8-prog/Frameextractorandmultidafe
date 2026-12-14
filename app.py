import argparse, atexit, io, json, math, re, shutil, subprocess, tempfile, threading, uuid, zipfile
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from flask import Flask, request, jsonify, send_file, send_from_directory
app=Flask(__name__, static_folder="static")
app.config["MAX_CONTENT_LENGTH"]=1024**3
root=Path(tempfile.mkdtemp(prefix="nth-frame-"))
atexit.register(shutil.rmtree,root,ignore_errors=True)
jobs={}
lock=threading.Lock()
def run(args, timeout=900):
    p=subprocess.run(args,capture_output=True,text=True,timeout=timeout)
    if p.returncode: raise RuntimeError(p.stderr[-1800:] or "Process failed")
    return p.stdout
def probe(path):
    data=json.loads(run(["ffprobe","-v","error","-show_streams","-show_format","-of","json",str(path)],30))
    v=next(x for x in data["streams"] if x["codec_type"]=="video")
    duration=float(data["format"].get("duration") or v.get("duration") or 0)
    if not math.isfinite(duration) or duration<=0: raise ValueError("Unknown video duration")
    return {"duration":duration,"width":v["width"],"height":v["height"],"fps":v.get("avg_frame_rate","0/1")}
def youtube_url(value):
    u=urlparse(value)
    if u.scheme!="https" or u.username or u.password: raise ValueError("Use an HTTPS YouTube URL")
    if u.hostname in ("youtube.com","www.youtube.com","m.youtube.com"):
        v=parse_qs(u.query).get("v",[""])[0] if u.path=="/watch" else u.path.split("/")[2] if re.fullmatch(r"/(shorts|live)/[\w-]+/?",u.path) else ""
    elif u.hostname=="youtu.be": v=u.path.strip("/")
    else: v=""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}",v): raise ValueError("Invalid YouTube video link")
    return "https://www.youtube.com/watch?v="+v
def job_worker(jid,url):
    j=jobs[jid]; folder=root/jid
    try:
        import yt_dlp
        def progress(d):
            if d.get("status")=="downloading": j["message"]="Downloading video"; j["progress"]=min(99,100*d.get("downloaded_bytes",0)/max(1,d.get("total_bytes") or d.get("total_bytes_estimate") or 1))
        with yt_dlp.YoutubeDL({"outtmpl":str(folder/"source.%(ext)s"),"format":"bv*[height<=1080]+ba/b[height<=1080]/b","merge_output_format":"mp4","noplaylist":True,"quiet":True,"max_filesize":1024**3,"socket_timeout":30,"match_filter":lambda info,**kw:"Video exceeds 20 minutes" if (info.get("duration") or 0)>1200 or info.get("is_live") else None,"progress_hooks":[progress]}) as y:
            info=y.extract_info(url,download=True)
        candidates=[p for p in folder.glob("source.*") if p.suffix not in (".part",".ytdl")]
        if not candidates: raise ValueError("No downloadable video returned")
        j["source"]=candidates[0]; j["meta"]=probe(j["source"]); j["status"]="ready"; j["progress"]=100
    except Exception as e: j.update(status="error",message=str(e))
def new_job():
    jid=uuid.uuid4().hex; folder=root/jid; folder.mkdir()
    jobs[jid]={"status":"loading","progress":0,"message":"Loading","frames":[]}
    return jid,folder
@app.get("/")
def index(): return app.send_static_file("index.html")
@app.post("/api/upload")
def upload():
    f=request.files.get("video")
    if not f: return jsonify(error="Choose a video"),400
    jid,folder=new_job(); j=jobs[jid]
    try:
        p=folder/"source.video"; f.save(p); j.update(source=p,meta=probe(p),status="ready",progress=100)
        return jsonify(id=jid)
    except Exception as e: jobs.pop(jid,None); shutil.rmtree(folder,ignore_errors=True); return jsonify(error=str(e)),400
@app.post("/api/youtube")
def youtube():
    try: url=youtube_url(request.json.get("url",""))
    except Exception as e: return jsonify(error=str(e)),400
    jid,_=new_job(); threading.Thread(target=job_worker,args=(jid,url),daemon=True).start(); return jsonify(id=jid)
@app.get("/api/job/<jid>")
def state(jid):
    j=jobs.get(jid)
    if not j: return jsonify(error="Job not found"),404
    return jsonify({k:v for k,v in j.copy().items() if k!="source"})
@app.get("/api/video/<jid>")
def video(jid):
    j=jobs.get(jid)
    if not j or "source" not in j: return "",404
    return send_file(j["source"],conditional=True,mimetype="video/mp4")
@app.get("/api/source/<jid>")
def source(jid):
    j=jobs.get(jid)
    if not j or "source" not in j: return "",404
    p=j["source"]; return send_file(p,as_attachment=True,download_name=p.name if p.suffix!=".video" else "source-video")
def extract_worker(jid,start,end,fps,fmt):
    j=jobs[jid]; folder=root/jid/"frames"; shutil.rmtree(folder,ignore_errors=True); folder.mkdir()
    try:
        args=["ffmpeg","-hide_banner","-loglevel","error","-nostdin","-ss",str(start),"-i",str(j["source"]),"-t",str(end-start),"-an","-vf",f"fps={fps}:start_time=0","-frames:v","2000"]
        if fmt=="jpg": args+=["-q:v","2"]
        args += [str(folder/("frame_%06d."+fmt))]
        p=subprocess.Popen(args,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
        expected=max(1,math.ceil((end-start)*fps))
        import time
        deadline=time.monotonic()+900
        try:
            while p.poll() is None:
                j["progress"]=min(99,len(list(folder.glob("frame_*")))*100/expected)
                if time.monotonic()>deadline: raise TimeoutError("Extraction timed out")
                time.sleep(.25)
            if p.returncode: raise RuntimeError(p.stderr.read().decode(errors="replace")[-1800:])
        finally:
            if p.poll() is None: p.kill(); p.wait()
            p.stderr.close()
        frames=[{"name":p.name,"time":round(start+i/fps,6)} for i,p in enumerate(sorted(folder.glob("frame_*")))]
        if not frames: raise ValueError("No frames extracted")
        j.update(status="done",progress=100,frames=frames,message="Extraction complete")
    except Exception as e: j.update(status="error",message=str(e))
@app.post("/api/extract/<jid>")
def extract(jid):
    j=jobs.get(jid)
    if not j: return jsonify(error="Job not found"),404
    try:
        d=request.json; start=float(d["start"]); end=float(d["end"]); fps=float(d["fps"]); fmt=d["format"]
        if not all(map(math.isfinite,(start,end,fps))) or not (0<=start<end<=j["meta"]["duration"]+.01 and .1<=fps<=120 and fmt in ("png","jpg") and math.ceil((end-start)*fps)<=2000): raise ValueError("Invalid range, FPS or format; maximum 2000 frames")
        with lock:
            if j["status"] not in ("ready","done","error") or "source" not in j: raise ValueError("Job is busy")
            j.update(status="extracting",progress=0,frames=[],message="Extracting frames")
        threading.Thread(target=extract_worker,args=(jid,start,end,fps,fmt),daemon=True).start()
        return jsonify(ok=True)
    except Exception as e: return jsonify(error=str(e)),400
@app.get("/api/frame/<jid>/<name>")
def frame(jid,name):
    if jid not in jobs or not re.fullmatch(r"frame_\d{6}\.(png|jpg)",name): return "",404
    return send_from_directory(root/jid/"frames",name,as_attachment=request.args.get("download")=="1")
@app.post("/api/zip/<jid>")
def batch(jid):
    j=jobs.get(jid)
    if not j or j["status"]!="done": return jsonify(error="No completed extraction"),400
    allowed={x["name"] for x in j["frames"]}; names=request.json.get("names",[])
    if not isinstance(names,list) or not names or not all(isinstance(n,str) and n in allowed for n in names): return jsonify(error="Invalid selection"),400
    archive=tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(archive,"w",zipfile.ZIP_STORED) as z:
            for n in dict.fromkeys(names): z.write(root/jid/"frames"/n,n)
        archive.seek(0); return send_file(archive,mimetype="application/zip",as_attachment=True,download_name="nth-frames.zip")
    except Exception: archive.close(); raise
@app.delete("/api/job/<jid>")
def clear(jid):
    with lock:
        j=jobs.get(jid)
        if not j: return jsonify(ok=True)
        if j["status"] in ("loading","extracting"): return jsonify(error="Job is busy"),409
        jobs.pop(jid); shutil.rmtree(root/jid,ignore_errors=True)
    return jsonify(ok=True)
if __name__=="__main__":
    parser=argparse.ArgumentParser(); parser.add_argument("--lan",action="store_true"); args=parser.parse_args()
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"): raise SystemExit("Install FFmpeg and ffprobe, then add them to PATH.")
    app.run(host="0.0.0.0" if args.lan else "127.0.0.1",port=8765,threaded=True)
