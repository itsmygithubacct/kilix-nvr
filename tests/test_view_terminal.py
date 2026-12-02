"""Exercise the pinned CLI with fake decoders and a private PTY."""
import contextlib
import fcntl
import os
from pathlib import Path
import pty
import re
import select
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import termios
import time

binary = str(Path("build/kilix-nvr").resolve())
mode = sys.argv[1]
noon = 1704110400
frame_header = re.compile(rb"\x1b_Ga=T,[^;]{0,180}?s=(\d+),v=(\d+)[,;]")

def size(fd, cols, rows):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH",rows,cols,cols*10,rows*20))

def frames(fd, seconds):
    until = time.monotonic()+seconds
    tail = b""
    found = []
    while time.monotonic()<until:
        if select.select([fd],[],[],.02)[0]:
            data=tail+os.read(fd,65536)
            for match in frame_header.finditer(data):
                if match.end()>len(tail):
                    found.append(match.groups())
            tail=data[-220:]
    return found

@contextlib.contextmanager
def terminal(args, env):
    master,slave=pty.openpty()
    size(slave,80,24)
    proc=subprocess.Popen([binary,*args],stdin=slave,stdout=slave,stderr=slave,env=env,start_new_session=True)
    try:
        yield master,slave,proc
    finally:
        if proc.poll() is None:
            os.write(master,b"q")
            end=time.monotonic()+2
            while proc.poll() is None and time.monotonic()<end:
                frames(master,.05)
        if proc.poll() is None:
            os.killpg(proc.pid,signal.SIGTERM)
        proc.wait(timeout=5)
        os.close(master)
        os.close(slave)

with tempfile.TemporaryDirectory() as temp:
    root=Path(temp).resolve()
    config=root/"rtsp/config"
    config.mkdir(parents=True,mode=0o700)
    config.parent.chmod(0o700)
    cam="cam1-"+str(os.getpid())
    config_file=config/"cameras.conf"
    config_file.write_text(f'[camera "{cam}"]\nmain = rtsp://example.invalid/stream\n')
    config_file.chmod(0o600)
    fake=root/"ffmpeg"
    fake.write_text("""#!/usr/bin/env python3
import os,sys,time
if '-version' in sys.argv:
    print('libavformat 61.0.0')
    sys.exit(0)
if '-vn' in sys.argv:
    sys.exit(1)
inp = sys.argv[sys.argv.index('-i')+1]
if inp.endswith('.mkv'):
    with open(os.environ['STARTS'],'a') as file:
        file.write('replay\\n')
while True:
    sys.stdout.buffer.write(bytes(640*360*4))
    sys.stdout.buffer.flush()
    time.sleep(.05)
""")
    fake.chmod(0o700)
    player=root/"ffplay"
    player.write_text('#!/usr/bin/env python3\nimport os,sys\nwith open(os.environ["PLAY_OFFSETS"], "a") as f: print(sys.argv[sys.argv.index("-ss")+1],file=f)\n')
    player.chmod(0o700)
    starts=root/"starts"
    starts.touch()
    env={**os.environ,"PATH":str(root)+":"+os.environ["PATH"],"TZ":"UTC",
         "KILIX_RTSP_HOME":str(config.parent),"KILIX_NVR_HOME":str(root/"nvr"),
         "KILIX_RTSP_FFMPEG":str(fake),"KILIX_SOUND_CLASSIFIER":"/bin/false",
         "STARTS":str(starts),"PLAY_OFFSETS":str(root/"offsets"),"KITTYFB_SKIP_PROBE":"1","KITTYFB_TRANSPORT":"inline"}
    def run(*args):
        return subprocess.run([binary,*args],env=env,check=True,capture_output=True)
    run("add",cam)
    run("events")
    with sqlite3.connect(root/"nvr/state/events.db") as db:
        db.execute("insert into event(camera,started,ended) values(?,?,?)",(cam,noon+20,noon+30))
    folder=root/"nvr/segments"/cam
    folder.mkdir(parents=True)
    segment=folder/"2024-01-01_12.00.00.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "color=size=16x16:rate=1:duration=60", "-c:v", "ffv1",
                    "-threads", "1", str(segment)], check=True)
    os.utime(segment,(noon+60,noon+60))
    args=["view",cam,"--no-detect"]
    if mode=="headless":
        out=root/"render.ppm"
        proc=subprocess.Popen([binary,*args,"--replay","--render",str(out)],env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
        try:
            assert proc.wait(timeout=8)==0 and out.read_bytes().startswith(b"P6")
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid,signal.SIGTERM)
                proc.wait()
