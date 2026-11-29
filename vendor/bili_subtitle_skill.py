"""
B站字幕自动提取 — 有字幕直接提取，无字幕用SiliconFlow ASR生成。
用法: python bili_subtitle_skill.py <BV号> [--page N]
"""
import json, os, sys, re, urllib.request, subprocess, uuid, ssl, time

# ========== 配置 ==========
SILICONFLOW_KEY = os.environ.get("SILICONFLOW_API_KEY", "")
ASR_URL = "https://api.siliconflow.cn/v1/audio/transcriptions"
ASR_MODEL = "FunAudioLLM/SenseVoiceSmall"
SKILL_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(SKILL_DIR, "字幕")
TEMP_DIR = os.path.join(SKILL_DIR, "temp_audio")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
CHUNK_SECONDS = 600  # 10分钟一片
MAX_RETRIES = 3

os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)

# SSL
ssl_ctx = ssl.create_default_context()
ssl_ctx.check_hostname = False
ssl_ctx.verify_mode = ssl.CERT_NONE
urllib.request.install_opener(urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=ssl_ctx)))

# ========== 工具 ==========
def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Referer": "https://www.bilibili.com"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()

def safe_filename(s):
    return re.sub(r'[\\/:*?"<>|]', '_', s)[:50]

# ========== B站 API ==========
def get_video_info(bvid):
    url = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
    data = json.loads(http_get(url))["data"]
    return {
        "bvid": bvid, "cid": data["cid"], "aid": data["aid"],
        "title": data["title"], "duration": data["duration"],
        "pages": len(data.get("pages", [])), "author": data["owner"]["name"],
        "page_list": data.get("pages", []),
    }

def get_subtitle_list(bvid, cid):
    url = f"https://api.bilibili.com/x/player/v2?bvid={bvid}&cid={cid}"
    data = json.loads(http_get(url))["data"]
    return data.get("subtitle", {}).get("subtitles", [])

def download_subtitle_json(subtitle_url):
    if subtitle_url.startswith("//"):
        subtitle_url = "https:" + subtitle_url
    data = json.loads(http_get(subtitle_url))
    body = data.get("body", [])
    lines = [item["content"] for item in body if item.get("content")]
    return "\n".join(lines), body

def get_audio_url(bvid, cid):
    """DASH API 直接拿音频流（不用 yt-dlp）"""
    url = f"https://api.bilibili.com/x/player/playurl?bvid={bvid}&cid={cid}&fnval=4048&fnver=0&fourk=1"
    data = json.loads(http_get(url))["data"]
    dash = data.get("dash", {})
    audios = dash.get("audio", [])
    if not audios:
        return None
    best = max(audios, key=lambda a: a.get("bandwidth", 0))
    return best["baseUrl"]

# ========== ASR（带分块+重试） ==========
def transcribe_chunk(file_path):
    """转写单个音频块，内置3次重试"""
    with open(file_path, "rb") as f:
        file_data = f.read()

    boundary = "----" + uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n"
            f"{ASR_MODEL}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"audio.m4a\"\r\nContent-Type: audio/mp4\r\n\r\n").encode()
    body += file_data
    body += f"\r\n--{boundary}--\r\n".encode()

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            req = urllib.request.Request(ASR_URL, data=body, headers={
                "Authorization": f"Bearer {SILICONFLOW_KEY}",
                "Content-Type": f"multipart/form-data; boundary={boundary}"})
            with urllib.request.urlopen(req, timeout=180) as r:
                result = json.loads(r.read())
            return result.get("text", "").strip()
        except Exception as e:
            if attempt == MAX_RETRIES:
                raise
            time.sleep(2 * attempt)

def transcribe_audio_chunked(audio_path):
    """大音频：ffmpeg分块 → 逐块ASR → 拼接"""
    # 先检查时长，短音频直接送
    probe = subprocess.run([
        "ffprobe", "-v", "quiet", "-show_entries", "format=duration",
        "-of", "csv=p=0", audio_path],
        capture_output=True, text=True, timeout=15)
    duration = float(probe.stdout.strip())

    if duration <= CHUNK_SECONDS:
        print(f"  Audio {duration:.0f}s, direct transcribe...")
        return transcribe_chunk(audio_path), duration

    # 长音频分块
    chunk_dir = os.path.join(TEMP_DIR, f"chunks_{uuid.uuid4().hex[:8]}")
    os.makedirs(chunk_dir, exist_ok=True)
    subprocess.run([
        "ffmpeg", "-y", "-i", audio_path, "-f", "segment",
        "-segment_time", str(CHUNK_SECONDS), "-c", "copy",
        "-reset_timestamps", "1",
        os.path.join(chunk_dir, "c_%03d.m4a")
    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)

    chunks = sorted(f for f in os.listdir(chunk_dir) if f.endswith(".m4a"))
    total = len(chunks)
    print(f"  Audio {duration:.0f}s, {total} chunks...")

    def process_chunk(filepath, label):
        """处理单个音频段：先试整体，失败则拆成2分钟子段重试"""
        kb = os.path.getsize(filepath) / 1024
        print(f"    {label} ({kb:.0f}KB)...", end=" ", flush=True)
        try:
            text = transcribe_chunk(filepath)
            print(f"OK ({len(text)} chars)")
            return text
        except Exception:
            pass  # fallback to sub-chunking

        # 拆成2分钟子段
        print(f"split...", end=" ", flush=True)
        sub_dir = os.path.join(TEMP_DIR, f"sub_{uuid.uuid4().hex[:8]}")
        os.makedirs(sub_dir, exist_ok=True)
        subprocess.run([
            "ffmpeg", "-y", "-i", filepath, "-f", "segment",
            "-segment_time", "120", "-c", "copy", "-reset_timestamps", "1",
            os.path.join(sub_dir, "s_%02d.m4a")
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        subs = sorted(f for f in os.listdir(sub_dir) if f.endswith(".m4a"))
        sub_text = ""
        for sn in subs:
            sp = os.path.join(sub_dir, sn)
            try:
                sub_text += transcribe_chunk(sp) + "\n"
            except Exception:
                sub_text += f"[FAIL:{sn}]\n"
        # 清理子段
        for f in os.listdir(sub_dir):
            os.remove(os.path.join(sub_dir, f))
        os.rmdir(sub_dir)
        print(f"OK ({len(sub_text)} chars via {len(subs)} sub-chunks)")
        return sub_text

    full_text = ""
    failed = []
    for i, cn in enumerate(chunks, 1):
        cp = os.path.join(chunk_dir, cn)
        text = process_chunk(cp, f"[{i}/{total}] {cn}")
        if text.startswith("[FAIL") or "[FAIL:" in text:
            failed.append(cn)
        full_text += text + "\n"

    # 清理chunks
    for f in os.listdir(chunk_dir):
        os.remove(os.path.join(chunk_dir, f))
    os.rmdir(chunk_dir)

    if failed:
        print(f"  WARNING: {len(failed)}/{total} chunks had sub-failures")
    return full_text, duration

# ========== 输出 ==========
def save_output(bvid, title, page_num, txt_content, video_info):
    safe = safe_filename(title)
    if page_num:
        safe = f"P{page_num}_{safe}"
    out_dir = os.path.join(OUTPUT_DIR, f"{bvid}_{safe}")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "subtitle.txt"), "w", encoding="utf-8") as f:
        f.write(txt_content)
    with open(os.path.join(out_dir, "video_info.json"), "w", encoding="utf-8") as f:
        json.dump(video_info, f, ensure_ascii=False, indent=2)
    return out_dir

# ========== 主流程 ==========
def extract(bvid, page_num=None):
    print(f"BV={bvid}", end="")
    page_msg = f" P{page_num}" if page_num else ""
    print(page_msg)

    # 1. 视频信息
    info = get_video_info(bvid)
    print(f"  Title: {info['title'][:60]}")
    print(f"  Author: {info['author']}  Pages: {info['pages']}")

    # 确定 cid 和 page title
    if page_num:
        pages = info["page_list"]
        target = next((p for p in pages if p["page"] == page_num), None)
        if not target:
            raise Exception(f"Page {page_num} not found (total {info['pages']} pages)")
        cid = target["cid"]
        part_title = target["part"]
        page_duration = target["duration"]
        print(f"  Page: {page_num}  Duration: {page_duration}s  cid: {cid}")
        print(f"  Part: {part_title}")
    else:
        cid = info["cid"]
        part_title = info["title"]
        page_duration = info["duration"]

    # 2. 字幕
    print(f"[1/3] Check subtitles...")
    subs = get_subtitle_list(bvid, cid)
    ai_sub = next((s for s in subs if s.get("lan") == "ai-zh"), None)
    zh_sub = next((s for s in subs if s.get("lan_doc") in ("中文（自动生成）", "中文")
                   or s.get("lan") == "zh-CN"), None)
    target = ai_sub or zh_sub or (subs[0] if subs else None)

    if target and target.get("subtitle_url"):
        print(f"  Found subtitle ({target.get('lan_doc', target.get('lan',''))})")
        txt, _ = download_subtitle_json(target["subtitle_url"])
        video_info = {"bvid": bvid, "cid": cid, "page": page_num,
                      "title": part_title, "duration": page_duration,
                      "author": info["author"]}
        return save_output(bvid, info["title"], page_num, txt, video_info)

    # 3. 无字幕 → DASH下载音频 → ASR
    print(f"[1/3] No subtitle, downloading audio via DASH API...")
    if not SILICONFLOW_KEY:
        raise Exception("SILICONFLOW_API_KEY not set")

    audio_url = get_audio_url(bvid, cid)
    if not audio_url:
        raise Exception("No audio stream found")

    audio_path = os.path.join(TEMP_DIR, f"{bvid}_p{page_num or 1}.m4a")
    print(f"  Downloading...")
    req = urllib.request.Request(audio_url, headers={
        "User-Agent": UA, "Referer": "https://www.bilibili.com"})
    with urllib.request.urlopen(req, timeout=300) as r:
        with open(audio_path, "wb") as f:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                f.write(chunk)
    mb = os.path.getsize(audio_path) / 1024 / 1024
    print(f"  Downloaded {mb:.1f}MB")

    # 4. ASR（自动分块+重试）
    print(f"[2/3] ASR transcribing...")
    text, duration = transcribe_audio_chunked(audio_path)
    print(f"  Total: {len(text)} chars")

    # 5. 保存 + 清理
    print(f"[3/3] Saving...")
    os.remove(audio_path)
    video_info = {"bvid": bvid, "cid": cid, "page": page_num,
                  "title": part_title, "duration": page_duration,
                  "author": info["author"]}
    return save_output(bvid, info["title"], page_num, text, video_info)

# ========== 入口 ==========
if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python bili_subtitle_skill.py <BV> [--page N]")
        print("Example: python bili_subtitle_skill.py BV1a14y187qn --page 150")
        sys.exit(1)

    bvid = sys.argv[1].strip()
    page_num = None
    if len(sys.argv) >= 4 and sys.argv[2] == "--page":
        page_num = int(sys.argv[3])

    if not re.match(r'^BV[a-zA-Z0-9]{10}$', bvid):
        print(f"ERROR: '{bvid}' not a valid BV号")
        sys.exit(1)

    try:
        out_dir = extract(bvid, page_num)
        print(f"\n[DONE] {out_dir}")
        print(f"  subtitle.txt")
        print(f"  video_info.json")
    except Exception as e:
        print(f"\n[FAILED] {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
