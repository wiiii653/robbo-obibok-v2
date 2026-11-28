"""Fallback Pouet + scene.org dla Party Music Grabber.

Uzywany, gdy DemoZoo API jest niedostepne (403 / sciana CF):
  - RANKI: pouet.net party_results.php (strona tekstowa ASCII — parsowana)
  - PLIKI: files.scene.org (browse /view/ — bez CF, bez tokenu)

Zgodnosc z glownym skryptem: importuje party_music_grabber jako pmg i uzywa
jego sanitize/copy_deduped/_download, zeby dedupe, kontrola bezpieczenstwa
archiwow i cache zostaly jednymi. Wynik: (downloaded, dupes, had_ranki, status)
  status: downloaded | dupes | waiting | no_pouet | no_ranks | skip
'waiting' = ranki sa, a pliki na scene.org jeszcze nie wgrane -> rejestr retry.
"""

from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
import urllib.parse
import zipfile
from pathlib import Path

UA = "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0"
POUET = "https://www.pouet.net"
SCENE = "https://files.scene.org"
SLEEP = 0.8
MAX_ZIP = 1_500_000_000  # guard na wielkie pakiety ukladu

# rozszerzenie -> katalog archiwum party (lustro classify() z glownego skryptu)
EXT_DIR = {
    ".sap": "atari_8_bit",
    ".sndh": "atari_ste",
    ".ym": "atari_ste",
    ".tc": "atari_ste",
    ".sid": "c64",
    ".mod": "amiga",
    ".xm": "pc",
    ".it": "pc",
    ".s3m": "pc",
    ".ay": "zx",
    ".nsf": "nes",
    ".vgm": "sms",
}
ARCHIVE_EXT = {".zip", ".7z", ".lha", ".lzh", ".rar"}

# nazwa compo -> katalog (gdy plik nie ma jednoznacznego rozszerzenia)
COMPO_DIR_HINTS = [
    ("POKEY", "atari_8_bit"),
    ("XL/XE", "atari_8_bit"),
    ("YM2149", "atari_ste"),
    ("ST/STE", "atari_ste"),
    ("4CHN", "atari_ste"),
    ("C64", "c64"),
    ("COMMODORE", "c64"),
    ("AMIGA", "amiga"),
    ("ZX", "zx"),
    ("SPECTRUM", "zx"),
    ("CHN", "pc"),
    ("PCM", "pc"),
]


def _http_get(url: str, out: Path | None = None, timeout: int = 40) -> bytes | None:
    cmd = ["curl", "-sL", "--max-time", str(timeout), "-A", UA]
    if out is not None:
        cmd += ["-o", str(out), "-w", "%{http_code}"]
    cmd.append(url)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout + 15)
    except Exception:
        return None
    if out is not None:
        code = r.stdout.decode("utf-8", "replace").strip()
        return code if code == "200" else None
    if r.returncode != 0:
        return None
    return r.stdout


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _base_name(name: str) -> str:
    """Nazwa party bez lat i edycji: 'Silly Venture 2k26WE' -> 'sillyventure'."""
    n = name.lower()
    n = re.sub(r"\b(2k\d{2}|19\d{2}|20\d{2}|\b\d{2}\b)", " ", n)
    n = re.sub(r"\b(winter|summer|spring|autumn|we|se|edition|ed)\b", " ", n)
    return re.sub(r"[^a-z0-9]+", "", n)


# ---------------------------------------------------------------- Pouet

_POUET_HOME_CACHE: list[dict] | None = None


def pouet_home_parties(force: bool = False) -> list[dict]:
    """Najnowsze party z glownej pouet: [{which, when, name, results}]."""
    global _POUET_HOME_CACHE
    if _POUET_HOME_CACHE is not None and not force:
        return _POUET_HOME_CACHE
    out: list[dict] = []
    try:
        raw = _http_get(f"{POUET}/")
        if not raw:
            return out
        s = raw.decode("utf-8", "replace")
        i = s.lower().find("latest parties")
        frag = s[i : i + 6000] if i >= 0 else ""
        if not frag:
            return out
        # linki: party.php?which=N&when=Y (czesciowo tez bez when) + results
        pairs = re.findall(
            r"href\s*=\s*[\"']party\.php\?which=(\d+)(?:&amp;|&)when=(\d{4})[\"'][^>]*>(.*?)</a>",
            frag,
            re.S,
        )
        res_ids = set(re.findall(r"party_results\.php\?which=(\d+)", frag))
        # nazwy: tekst poprzedzajacy pierwszy link partii w bloku
        for which, when, inner in pairs:
            name = html.unescape(re.sub(r"<[^>]+>", " ", inner)).strip()
            if not name:
                continue
            out.append(
                {"which": int(which), "when": int(when), "name": name, "results": which in res_ids}
            )
        # dedupe (which,when)
        seen = set()
        dedup = []
        for e in out:
            k = (e["which"], e["when"])
            if k not in seen:
                seen.add(k)
                dedup.append(e)
        out = dedup
    except Exception:
        return out
    _POUET_HOME_CACHE = out
    return out


def resolve_pouet(party_name: str, end_date: str) -> tuple[int, int] | None:
    """Znajduj (which, when) na pouet dla nazwy z DemoZoo."""
    year = int(end_date[:4]) if end_date and end_date[:4].isdigit() else None
    base = _base_name(party_name)
    if not base:
        return None
    cands = pouet_home_parties()
    best = None
    for e in cands:
        eb = _base_name(e["name"])
        if not eb or (eb not in base and base not in eb):
            continue
        if year is not None and int(e["when"]) != year:
            continue
        if e["results"]:
            return (e["which"], e["when"])
        best = (e["which"], e["when"])
    return best


def parse_pouet_results(which: int, when: int) -> list[tuple[str, int, str, str]]:
    """[(compo, rank, title, author)] ze strony party_results (ASCII)."""
    raw = _http_get(f"{POUET}/party_results.php?which={which}&when={when}")
    if not raw:
        return []
    s = raw.decode("utf-8", "replace")
    text = html.unescape(re.sub(r"<[^>]+>", "\n", s))
    lines = text.split("\n")
    compos: dict[str, list[tuple[int, str, str]]] = {}
    current = None
    sec_re = re.compile(r"([A-Z0-9][A-Z0-9 /\-]*COMPO)")
    row_re = re.compile(r"^\|\s*(\d{2})\.\s*(.+?)\.{3,}\s*(\S.*?)\s{2,}[\d.,]+\s*\|\s*$")
    for ln in lines:
        sline = ln.strip()
        m = sec_re.search(sline)
        if m and "TITLE" not in sline and "official" not in sline.lower():
            name = m.group(1).strip()
            if name not in compos:
                compos[name] = []
                current = name
            continue
        if current:
            r = row_re.match(sline)
            if r:
                compos[current].append((int(r.group(1)), r.group(2).strip(), r.group(3).strip()))
    out = []
    for compo, rows in compos.items():
        if "MUSIC" not in compo.upper():
            continue
        if "2600" in compo or "7800" in compo or "LYNX" in compo or "JAGUAR" in compo:
            continue  # brak katalogow platform w archiwum
        for rank, title, author in rows:
            out.append((compo, rank, title, author))
    return out


def compo_to_dir(compo: str) -> str | None:
    c = compo.upper()
    for hint, d in COMPO_DIR_HINTS:
        if hint in c:
            return d
    return None


# ------------------------------------------------------------ scene.org


def scene_party_dir(party_name: str, end_date: str) -> str | None:
    """Znajduj katalog party na files.scene.org po nazwie (browse <rok>/)."""
    year = end_date[:4] if end_date and end_date[:4].isdigit() else None
    if not year:
        return None
    raw = _http_get(f"{SCENE}/browse/parties/{year}/")
    if not raw:
        return None
    s = raw.decode("utf-8", "replace")
    base = _base_name(party_name)
    if not base:
        return None
    dirs = set(re.findall(rf"href\s*=\s*[\"']({SCENE}/browse/parties/{year}/[^\"']+/)[\"']", s))
    # tez wzgledne
    dirs |= set(
        f"{SCENE}/browse/parties/{year}/{m}/"
        for m in re.findall(r"href\s*=\s*[\"']((?!https?)[^\"'/]+/)[\"']", s)
    )
    month = int(end_date[5:7]) if len(end_date) >= 7 and end_date[5:7].isdigit() else None
    prefer_winter = month in (11, 12, 1, 2, 3)
    prefer_summer = month in (6, 7, 8, 9)
    best, best_score = None, 0
    for d in dirs:
        slug = d.rstrip("/").split("/")[-1].lower()
        season_bonus = 0
        if prefer_winter and "winter" in slug:
            season_bonus = 5
        if prefer_summer and "summer" in slug:
            season_bonus = 5
        slug_base = re.sub(r"(19\d{2}|20\d{2}|\d{2})(winter|summer|we|se|spring|autumn)?", "", slug)
        slug_base = re.sub(r"[^a-z0-9]+", "", slug_base)
        score = 0
        if slug_base and (slug_base in base or base in slug_base):
            score += 10
        # wspolne dlugie tokeny
        for tok in re.findall(r"[a-z]{4,}", base):
            if tok in slug:
                score += 3
        if year[2:] in slug or year in slug:
            score += 2
        score += season_bonus
        if score > best_score:
            best, best_score = d, score
    return best if best_score >= 10 else None


def scene_list_files(dir_url: str) -> list[tuple[str, str]]:
    """[(nazwa, url_view)] — pliki w katalogu i w podkatalogach (1 poziom).

    Zwraca adresy /view/ — konwersja na dzialajace mirrorzy robi sie
    w _download_scene() przy pobieraniu.
    """
    view_pat = r"""href\s*=\s*["']([^"']+)["']"""
    subs_pat = r"""href\s*=\s*["'](""" + re.escape(SCENE) + r"""/browse/[^"']+/)["']"""
    files: list[tuple[str, str]] = []

    def scan(text: str) -> None:
        for u in re.findall(view_pat, text):
            if "/view/" in u and u.startswith(SCENE):
                name = urllib.parse.unquote(u.split("/")[-1])
                files.append((name, u))

    raw = _http_get(dir_url)
    if not raw:
        return []
    s = raw.decode("utf-8", "replace")
    scan(s)
    subs = {x for x in set(re.findall(subs_pat, s)) if x.startswith(dir_url) and x != dir_url}
    for sub in sorted(subs)[:12]:
        time.sleep(SLEEP)
        r2 = _http_get(sub)
        if r2:
            scan(r2.decode("utf-8", "replace"))
    seen: set = set()
    out: list[tuple[str, str]] = []
    for item in files:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _match_title(title: str, filename: str) -> bool:
    nt = _norm(title)
    nf = _norm(Path(filename).stem)
    if not nt or not nf:
        return False
    return nt in nf or (len(nt) >= 6 and nf in nt)


def _download_scene(view_url: str, dest: Path) -> str | None:
    """Pobiera plik z files.scene.org mimo padnietych mirrorow.

    /view/ to strona HTML, /get/ potrafi przekierowac na martwy mirror
    (zmierzone: plain get i get:ca wisza ~18 s; archive.scene.org i
    warianty de/fi/no/pl/jp odpowiadaja w ~1 s). Probuje kandydatow po
    kolei z krotkim limitem czasu i odrzuca odpowiedzi HTML.
    """
    if "/view/" not in view_url:
        # juz /get/ — potraktuj jak sciezke wzgledna
        path = view_url.split("/get/", 1)[-1].split("/get:", 1)[-1]
        if "/" in path:
            path = path.split("/", 1)[1]
    else:
        path = view_url.split("/view/", 1)[1]
    cands = [
        f"http://archive.scene.org/pub/{path}",
        f"https://files.scene.org/get:de-https/{path}",
        f"https://files.scene.org/get:fi-https/{path}",
        f"https://files.scene.org/get:no-https/{path}",
        f"https://files.scene.org/get:pl-https/{path}",
        f"https://files.scene.org/get:jp-http/{path}",
        f"https://files.scene.org/get/{path}",
    ]
    for url in cands:
        dest.unlink(missing_ok=True)
        cmd = [
            "curl",
            "-sL",
            "--max-time",
            "35",
            "--max-filesize",
            str(MAX_ZIP),
            "-A",
            UA,
            "-o",
            str(dest),
            "-w",
            "%{http_code}",
            url,
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=45)
        except Exception:
            continue
        code = r.stdout.decode("utf-8", "replace").strip()
        if code != "200" or not dest.exists() or dest.stat().st_size == 0:
            continue
        try:
            head = dest.open("rb").read(64).lstrip().lower()
        except OSError:
            continue
        if head.startswith(b"<!doc") or head.startswith(b"<html") or head.startswith(b"<?xml"):
            continue  # zamiast pliku przyszla strona HTML
        return "200"
    dest.unlink(missing_ok=True)
    return None


# ------------------------------------------------------------- glowne


def fallback_party(
    party_name: str,
    end_date: str,
    top: int,
    party_root: Path,
    dry_run: bool = False,
) -> tuple[int, int, bool, str]:
    """Zwraca (downloaded, dupes, had_ranki, status)."""
    import party_music_grabber as pmg  # lazy — brak cyklu przy starcie

    resolved = resolve_pouet(party_name, end_date)
    if not resolved:
        print("    [fb] brak strony wyników Pouet dla tej nazwy (pominąłem)")
        return (0, 0, False, "no_pouet")
    which, when = resolved
    print(f"    [fb] pouet results which={which}&when={when}")
    ranks = parse_pouet_results(which, when)
    if not ranks:
        print("    [fb] strona wyników bez sekcji muzycznych")
        return (0, 0, False, "no_ranks")

    # top-N per compo, zachowac kolejnosc ranga
    per_compo: dict[str, list[tuple[int, str, str]]] = {}
    for compo, rank, title, author in ranks:
        per_compo.setdefault(compo, []).append((rank, title, author))
    targets: list[tuple[str, int, str]] = []
    for compo, rows in per_compo.items():
        rows.sort(key=lambda r: r[0])
        d = compo_to_dir(compo)
        if not d:
            continue
        for rank, title, author in rows[:top]:
            targets.append((d, rank, title))
    print(f"    [fb] {len(targets)} celow z rankingu w {len(per_compo)} compo muzycznych")
    if not targets:
        return (0, 0, True, "no_ranks")

    dir_url = scene_party_dir(party_name, end_date)
    if not dir_url:
        print("    [fb] brak katalogu party na files.scene.org")
        return (0, 0, True, "waiting")
    print(f"    [fb] scene.org: {dir_url}")
    files = scene_list_files(dir_url)
    if not files:
        print("    [fb] katalog pusty — pliki jeszcze nie wgrane")
        return (0, 0, True, "waiting")

    cache_names: set[str] = set()
    try:
        cache = json.loads(
            (Path(pmg.__file__).resolve().parent.parent / "party_cache_local.json").read_text()
        )
        for t in cache.get("tracks", []):
            cache_names.add(Path(t.get("path", "")).name.lower())
    except Exception:
        pass

    root = Path(pmg.__file__).resolve().parent.parent
    (root / "var").mkdir(exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="fb_party_", dir=str(root / "var")))
    downloaded = dupes = 0
    waiting = False
    try:
        # 1) pliki leżące luzem
        for name, url in files:
            ext = Path(name).suffix.lower()
            if ext not in EXT_DIR:
                continue
            for d, rank, title in targets:
                if not _match_title(title, name):
                    continue
                if name.lower() in cache_names:
                    print(f"    [fb] duplikat (cache): {name}")
                    dupes += 1
                    continue
                if dry_run:
                    print(f"    [fb] DRY-RUN pobrałby: {name} -> {d}/")
                    downloaded += 1
                    continue
                dest_tmp = tmp / name
                code = _download_scene(url, dest_tmp)
                if code != "200" or not dest_tmp.exists() or dest_tmp.stat().st_size == 0:
                    print(f"    [fb] pobranie nieudane: {name} (HTTP {code})")
                    continue
                dest_dir = party_root / d
                dest_dir.mkdir(parents=True, exist_ok=True)
                outp = pmg.copy_deduped(dest_tmp, dest_dir / name)
                if outp is None:
                    dupes += 1
                else:
                    downloaded += 1
                    print(
                        f"    [fb] OK {outp.relative_to(party_root.parent)} ({outp.stat().st_size} B)"
                    )
                cache_names.add(name.lower())
                time.sleep(pmg.SLEEP_BETWEEN)
                break

        # 2) paczki (ukladu) — selektywne wypakowanie po tytulach
        for name, url in files:
            ext = Path(name).suffix.lower()
            if ext not in ARCHIVE_EXT:
                continue
            missing = [
                (d, rank, title)
                for d, rank, title in targets
                if not any(_match_title(title, fn) for fn, _ in files)
            ]
            if not missing:
                continue
            if dry_run:
                print(f"    [fb] DRY-RUN rozpakowałby: {name} (celow brakujących: {len(missing)})")
                waiting = False
                continue
            # rozmiar kontrolowany po pobraniu (MAX_ZIP) i przez --max-filesize
            ztmp = tmp / name
            code = _download_scene(url, ztmp)
            if code != "200" or not ztmp.exists():
                print(f"    [fb] pobranie paczki nieudane: {name} (HTTP {code})")
                waiting = True
                continue
            if ztmp.stat().st_size > MAX_ZIP:
                print(f"    [fb] {name} po pobraniu za duży ({ztmp.stat().st_size} B) — kasuję")
                ztmp.unlink(missing_ok=True)
                waiting = True
                continue
            try:
                with zipfile.ZipFile(ztmp) as zf:
                    for info in zf.infolist():
                        if info.is_dir() or not pmg._is_safe_archive_member(info.filename):
                            continue
                        base = Path(info.filename).name
                        ext2 = Path(base).suffix.lower()
                        if ext2 not in EXT_DIR:
                            continue
                        hit = next(
                            ((d, t) for d, r, t in missing if _match_title(t, base)),
                            None,
                        )
                        if not hit:
                            continue
                        d, title = hit
                        if base.lower() in cache_names:
                            dupes += 1
                            continue
                        with zf.open(info) as src, open(tmp / base, "wb") as out:
                            while True:
                                chunk = src.read(1 << 16)
                                if not chunk:
                                    break
                                out.write(chunk)
                        dest_dir = party_root / d
                        dest_dir.mkdir(parents=True, exist_ok=True)
                        outp = pmg.copy_deduped(tmp / base, dest_dir / base)
                        if outp is None:
                            dupes += 1
                        else:
                            downloaded += 1
                            print(
                                f"    [fb] OK z paczki {name}: {outp.relative_to(party_root.parent)}"
                            )
                        cache_names.add(base.lower())
            except zipfile.BadZipFile:
                print(f"    [fb] uszkodzona paczka: {name}")
                waiting = True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if downloaded or dupes:
        return (downloaded, dupes, True, "downloaded" if downloaded else "dupes")
    # ranki byly, plikow brak — czekamy na wgranie na scene.org
    return (0, 0, True, "waiting" if not waiting else "waiting")
