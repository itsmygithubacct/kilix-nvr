"""Exercise the pinned CLI with fake decoders and a private PTY."""
import contextlib
import fcntl
import os
from contextlib import closing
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

binary = str(Path(sys.argv[2] if len(sys.argv) > 2 else "build/kilix-nvr").resolve())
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

def wait_for_frame(fd):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if frames(fd, .25):
            return
    raise AssertionError("viewer produced no graphics frame")

def header_pixels(fd):
    """Read a complete inline RGB frame and return its toolbar."""
    import base64
    import zlib
    chunks = []
    data = bytearray()
    packet = re.compile(rb"\x1b_G([^;\x1b]*);([A-Za-z0-9+/=]*)\x1b\\")
    until = time.monotonic() + 3
    while time.monotonic() < until:
        if not select.select([fd], [], [], .1)[0]:
            continue
        data.extend(os.read(fd, 65536))
        for match in list(packet.finditer(bytes(data))):
            metadata, payload = match.groups()
            if metadata.startswith(b"a=T,"):
                chunks = [payload]
            elif metadata.startswith(b"m=") and chunks:
                chunks.append(payload)
            if chunks and metadata.endswith(b"m=0"):
                pixels = zlib.decompress(base64.b64decode(b"".join(chunks)))
                return pixels[:800 * 26 * 3]
        complete = data.rfind(b"\x1b\\")
        if complete >= 0:
            del data[:complete + 2]
    raise AssertionError("no complete frame")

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

    def wait_for_replays(fd, count):
        # The toolbar can appear before the decoder starts. Drain the
        # terminal until the fake decoder logs the requested seek.
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if len(starts.read_text().splitlines()) >= count:
                break
            frames(fd, .05)
        assert starts.read_text().splitlines() == ["replay"] * count

    env={**os.environ,"PATH":str(root)+":"+os.environ["PATH"],"TZ":"UTC",
         "KILIX_RTSP_HOME":str(config.parent),"KILIX_NVR_HOME":str(root/"nvr"),
         "KILIX_RTSP_FFMPEG":str(fake),"KILIX_SOUND_CLASSIFIER":"/bin/false",
         "STARTS":str(starts),"PLAY_OFFSETS":str(root/"offsets"),"KITTYFB_SKIP_PROBE":"1","KITTYFB_TRANSPORT":"inline"}
    # The PTY is the terminal: an enclosing tmux would wrap every frame.
    env.pop("TMUX",None)
    def run(*args):
        return subprocess.run([binary,*args],env=env,check=True,capture_output=True)
    run("add",cam)
    run("events")
    with closing(sqlite3.connect(root/"nvr/state/events.db")) as db, db:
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
    elif mode=="keys":
        with terminal(["view","--no-detect"],env) as (master,slave,proc):
            wait_for_frame(master)
            grid=header_pixels(master)
            os.write(master,b"\t")
            frames(master,.3)
            assert header_pixels(master)!=grid
            os.write(master,b"\r")
            wait_for_replays(master, 1)
            frames(master,.8)
            assert starts.read_text().splitlines()==["replay"]
            os.write(master,b"\x1b")
            frames(master,.6)
            assert proc.poll()==0
        with terminal(["review"],env) as (master,slave,proc):
            wait_for_frame(master)
            os.write(master,b"\x1b")
            frames(master,.6)
            assert proc.poll()==0
    elif mode=="reviewmark":
        def reviewed():
            with closing(sqlite3.connect(root/"nvr/state/events.db")) as db, db:
                return db.execute("select reviewed from event where camera=?",(cam,)).fetchone()[0]
        assert reviewed()==0
        with terminal(["review"],env) as (master,slave,proc):
            wait_for_frame(master)
            os.write(master,b"m")
            frames(master,.6)
            assert reviewed()>0
            # New items only: the list is empty, so m marks nothing.
            os.write(master,b"u")
            frames(master,.4)
            os.write(master,b"m")
            frames(master,.4)
            assert reviewed()>0
            os.write(master,b"u")
            frames(master,.4)
            os.write(master,b"m")
            frames(master,.6)
            assert reviewed()==0
            os.write(master,b"q")
            frames(master,.6)
            assert proc.poll()==0
    elif mode=="hangup":
        for disconnect_input in (True, False):
            reader,keyboard=pty.openpty()
            display,output=pty.openpty()
            size(output,80,24)
            proc=subprocess.Popen([binary,"review"],stdin=keyboard,stdout=output,stderr=subprocess.PIPE,env=env,start_new_session=True)
            try:
                assert frames(display,.6)
                if disconnect_input:
                    os.close(reader)
                else:
                    os.close(display)
                    for _ in range(5):
                        os.write(reader,b"j")
                        time.sleep(.1)
                assert proc.wait(timeout=2)!=0
                assert proc.stderr.read()
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait()
                proc.stderr.close()
                for fd in (reader,keyboard,display,output):
                    try: os.close(fd)
                    except OSError: pass
    elif mode=="resize":
        with terminal(["review"],env) as (master,slave,proc):
            assert (b'800',b'460') in frames(master,.8)
            size(slave,96,30)
            proc.send_signal(signal.SIGWINCH)
            assert (b'960',b'580') in frames(master,.8)
    elif mode=="unmute":
        with terminal([*args,"--replay"],env) as (master,slave,proc):
            frames(master,1)
            os.write(master,b"m")
            frames(master,2)
            os.write(master,b"m")
            frames(master,.6)
            offsets=list(map(int,(root/"offsets").read_text().splitlines()))
            assert len(offsets)==2 and offsets[1]>offsets[0]
    elif mode=="paused":
        with terminal([*args,"--replay"],env) as (master,slave,proc):
            wait_for_frame(master)
            os.write(master,b" ")
            frames(master,.3)
            assert len(frames(master,1)) <= 2
    elif mode=="picture":
        with terminal([*args,"--replay"],env) as (master,slave,proc):
            wait_for_frame(master)
            wait_for_replays(master, 1)
            os.write(master,b"\x1b[<0;293;100M")
            frames(master,.8)
            assert starts.read_text().splitlines()==["replay"]
    elif mode=="retired":
        with closing(sqlite3.connect(root/"nvr/state/events.db")) as db, db:
            db.executemany("insert into event(camera,started,ended) values('cam2',?,?)",
                           [(noon+100+i,noon+101+i) for i in range(64)])
        run("remove",cam)
        run(*args,"--replay","--render",str(root/"archived.ppm"),"--seconds","5")
        assert starts.read_text().splitlines()==["replay"]
    elif mode=="soundlogs":
        fake.write_text(fake.read_text().replace("if '-vn' in sys.argv:\n    sys.exit(1)",
            "if '-vn' in sys.argv:\n    print('decoder-ready',file=sys.stderr,flush=True)\n    while True:\n        sys.stdout.buffer.write(bytes([0,64])*16000); sys.stdout.buffer.flush(); time.sleep(.05)"))
        classifier=root/"classifier"
        classifier.write_text("#!/usr/bin/env python3\nimport struct,sys\nprint('classifier-ready',file=sys.stderr,flush=True)\nwhile len(sys.stdin.buffer.read(32000))==32000:\n    sys.stdout.buffer.write(struct.pack('<120f',2,.99,0,0,0,0,*([0]*114)));sys.stdout.buffer.flush()\n")
        classifier.chmod(0o700)
        env["KILIX_SOUND_CLASSIFIER"]=str(classifier)
        with terminal(args,env) as (master,slave,proc):
            assert frames(master,2)
            logs=root/"nvr/state"
            assert 'decoder-ready' in (logs/'ffmpeg-audio.log').read_text()
            assert 'classifier-ready' in (logs/'classify.log').read_text()
            assert 'decoder-ready' not in (logs/'classify.log').read_text()
        with closing(sqlite3.connect(root/"nvr/state/events.db")) as db, db:
            assert db.execute("select max(audio) from pulse").fetchone()[0] >= .49
    elif mode=="slowsound":
        # R4-23: a classifier that takes seconds per window must not hold
        # up the picture; the view reads its listener without blocking.
        fake.write_text(fake.read_text().replace("if '-vn' in sys.argv:\n    sys.exit(1)",
            "if '-vn' in sys.argv:\n    while True:\n        sys.stdout.buffer.write(bytes([0,64])*16000); sys.stdout.buffer.flush(); time.sleep(.05)"))
        classifier=root/"classifier"
        classifier.write_text("#!/usr/bin/env python3\nimport struct,sys,time\nwhile len(sys.stdin.buffer.read(32000))==32000:\n    time.sleep(4)\n    sys.stdout.buffer.write(struct.pack('<120f',2,.99,0,0,0,0,*([0]*114)));sys.stdout.buffer.flush()\n")
        classifier.chmod(0o700)
        env["KILIX_SOUND_CLASSIFIER"]=str(classifier)
        with terminal(args,env) as (master,slave,proc):
            wait_for_frame(master)
            shown=frames(master,3)
            assert len(shown)>=10,len(shown)
    elif mode=="drag":
        with terminal([*args,"--replay"],env) as (master,slave,proc):
            wait_for_frame(master)
            wait_for_replays(master, 1)
            os.write(master,b"\x1b[<0;293;412M")
            for _ in range(3):
                os.write(master,b"\x1b[<32;293;412M")
                frames(master,.25)
            os.write(master,b"\x1b[<0;293;412m")
            wait_for_replays(master, 2)
            frames(master,.8)
            assert starts.read_text().splitlines() == ["replay", "replay"]
