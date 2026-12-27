#!/usr/bin/env python3
"""Use your VS Code file icons in GNOME Files.

Reads the file icon theme VS Code is using on this machine and builds a GNOME
icon theme ("VSCode-Files") from it. Only file types without an icon of their own in
your current GNOME theme are changed; everything else keeps the icon it has.

  python3 vscode-icons-to-gnome.py --dry-run       show what would happen
  python3 vscode-icons-to-gnome.py                 install, or refresh
  python3 vscode-icons-to-gnome.py --all           also replace GNOME's own icons
  python3 vscode-icons-to-gnome.py --list          show the available themes
  python3 vscode-icons-to-gnome.py --theme ID      use a specific theme
  python3 vscode-icons-to-gnome.py --uninstall     undo everything

Everything is written under ~/.local/share; root is not needed.
The built-in Seti theme is a font, so it needs: sudo dnf install python3-fonttools
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

HOME = Path.home()
DATA = Path(os.environ.get("XDG_DATA_HOME") or HOME / ".local/share")
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config")
NAME = "VSCode-Files"
THEME_DIR = DATA / "icons" / NAME
MIME_DIR = DATA / "mime"
MIME_XML = MIME_DIR / "packages" / "vscode-file-icons.xml"
PREFIX = "x-vscicon-"  # marks the MIME types this script creates

BUILTIN_GLOBS = [
    "/usr/share/code*", "/usr/share/codium*", "/usr/share/vscodium*",
    "/usr/lib/code*", "/opt/visual-studio-code*", "/opt/vscodium*",
    "/snap/code/current/usr/share/code",
    "/var/lib/flatpak/app/com.visualstudio.code/current/active/files/extra/vscode",
    "/var/lib/flatpak/app/com.vscodium.codium/current/active/files/share/codium",
    str(DATA / "flatpak/app/com.visualstudio.code/current/active/files/extra/vscode"),
    str(DATA / "flatpak/app/com.vscodium.codium/current/active/files/share/codium"),
]
USER_EXT_DIRS = [
    HOME / ".vscode/extensions", HOME / ".vscode-insiders/extensions",
    HOME / ".vscode-oss/extensions",
    HOME / ".var/app/com.visualstudio.code/data/vscode/extensions",
    HOME / ".var/app/com.vscodium.codium/data/codium/extensions",
]
SETTINGS = [
    CONFIG / "Code/User/settings.json",
    HOME / ".var/app/com.visualstudio.code/config/Code/User/settings.json",
    CONFIG / "VSCodium/User/settings.json",
    HOME / ".var/app/com.vscodium.codium/config/VSCodium/User/settings.json",
    CONFIG / "Code - Insiders/User/settings.json",
]
# Linux thinks these are MPEG video, Qt translations or Tiled maps.
TYPESCRIPT = {"ts", "tsx", "mts", "cts"}
# A file showing one of these has no icon of its own: they are the blank page,
# the page with lines and the generic script icon.
PLACEHOLDERS = {"text-x-generic", "text-x-script", "text-x-source", "application-x-generic",
                "application-octet-stream", "unknown"}


def load_jsonc(path):
    """JSON that may contain comments and trailing commas."""
    text = path.read_text(encoding="utf-8-sig")
    string = r'("(?:\\.|[^"\\])*")'
    text = re.sub(string + r"|//[^\n]*|/\*.*?\*/", lambda m: m[1] or "", text, flags=re.S)
    text = re.sub(string + r"|,(?=\s*[}\]])", lambda m: m[1] or "", text)
    return json.loads(text) if text.strip() else {}


def run(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True).stdout.strip()
    except FileNotFoundError:
        return ""


def current_icon_theme():
    return run("gsettings", "get", "org.gnome.desktop.interface", "icon-theme").strip("'")


def set_icon_theme(name):
    run("gsettings", "set", "org.gnome.desktop.interface", "icon-theme", name)


def restore_icon_theme(name):
    # Prefer clearing the setting, so nothing is left behind if it was the default.
    run("gsettings", "reset", "org.gnome.desktop.interface", "icon-theme")
    if current_icon_theme() != name:
        set_icon_theme(name)


# ---------------------------------------------------------------- VS Code side

def find_extensions(vscode_dir):
    roots = [Path(vscode_dir)] if vscode_dir else [
        p for g in BUILTIN_GLOBS for p in Path("/").glob(g.lstrip("/"))]
    dirs = [d for r in roots for pat in ("extensions", "resources/app/extensions",
                                       "*/resources/app/extensions", "*/extensions")
            for d in r.glob(pat)]
    found = []
    for d in dirs + USER_EXT_DIRS:
        manifests = d.glob("*/package.json") if d.is_dir() else []
        # Oldest first, so that the newest installed version wins later on.
        for manifest in sorted(manifests, key=lambda p: p.stat().st_mtime):
            try:
                data = load_jsonc(manifest)
            except (ValueError, OSError):
                continue
            found.append((manifest.parent, data.get("contributes") or {}))
    return found


def wanted_theme():
    files = [p for p in SETTINGS if p.is_file()]
    for path in sorted(files, key=lambda p: -p.stat().st_mtime):
        try:
            theme = load_jsonc(path).get("workbench.iconTheme")
        except ValueError:
            print(f"warning: could not parse {path}", file=sys.stderr)
            continue
        if theme:
            return theme
    return "vs-seti"  # VS Code's default


def read_theme(path, light, extensions):
    """Return (definitions, fonts, {extension: icon}, {filename: icon})."""
    raw = load_jsonc(path)
    override = raw.get("light", {}) if light else {}

    def section(key):
        merged = {**raw.get(key, {}), **override.get(key, {})}
        return {k.lower(): v for k, v in merged.items()}

    exts, names, langs = section("fileExtensions"), section("fileNames"), section("languageIds")
    # Themes often say "python" rather than ".py"; extensions know which is which.
    for _, contributes in extensions:
        for lang in contributes.get("languages") or []:
            icon = langs.get(str(lang.get("id", "")).lower())
            if icon:
                for ext in lang.get("extensions") or []:
                    exts.setdefault(ext.lower().lstrip("."), icon)
                for name in lang.get("filenames") or []:
                    names.setdefault(name.lower(), icon)
    defs = raw.get("iconDefinitions", {})
    ok = lambda k, v: v in defs and k and not re.search(r"[/*?\[\]\s]", k)
    return (defs, raw.get("fonts") or [],
            {k: v for k, v in exts.items() if ok(k, v)},
            {k: v for k, v in names.items() if ok(k, v)})


class IconWriter:
    """Produces an icon file from a VS Code icon definition."""

    def __init__(self, theme_json, defs, fonts):
        self.base, self.defs, self.fonts, self.loaded = theme_json.parent, defs, fonts, {}

    def font(self, font_id):
        if font_id not in self.loaded:
            try:
                from fontTools.ttLib import TTFont
            except ImportError:
                sys.exit("This icon theme is a font. Install the converter and run again:\n"
                         "  sudo dnf install python3-fonttools")
            spec = next((f for f in self.fonts if f.get("id") == font_id), self.fonts[0])
            font = TTFont(self.base / spec["src"][0]["path"])
            self.loaded[font_id] = (font, font.getGlyphSet(), font.getBestCmap())
        return self.loaded[font_id]

    def render(self, icon):
        """Return (suffix, bytes), or None if the icon can't be converted."""
        d = self.defs[icon]
        if d.get("iconPath"):
            src = self.base / d["iconPath"]
            if src.suffix.lower() in (".svg", ".png") and src.is_file():
                return src.suffix.lower(), src.read_bytes()
            return None
        if not d.get("fontCharacter") or not self.fonts:
            return None
        from_font = self.font(d.get("fontId"))
        from fontTools.pens.boundsPen import BoundsPen
        from fontTools.pens.svgPathPen import SVGPathPen
        _, glyphs, cmap = from_font
        char = d["fontCharacter"]
        code = int(char[1:], 16) if char.startswith("\\") else ord(char[0])
        if code not in cmap:
            return None
        glyph = glyphs[cmap[code]]
        bounds, pen = BoundsPen(glyphs), SVGPathPen(glyphs)
        glyph.draw(bounds)
        glyph.draw(pen)
        if not bounds.bounds:
            return None
        x0, y0, x1, y1 = bounds.bounds
        side = max(x1 - x0, y1 - y0) * 1.15  # a little breathing room
        tx, ty = side / 2 - (x0 + x1) / 2, side / 2 + (y0 + y1) / 2
        color = d.get("fontColor") or "#8a8a8a"
        return ".svg", (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" '
            f'viewBox="0 0 {side:g} {side:g}"><path fill={quoteattr(color)} '
            f'transform="matrix(1 0 0 -1 {tx:g} {ty:g})" d="{pen.getCommands()}"/></svg>\n'
        ).encode()


# ------------------------------------------------------------------ Linux side

def system_globs():
    """{pattern: [MIME types, best match first]} for everything but our own types."""
    dirs = [str(DATA)] + (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    found, sensitive = defaultdict(dict), set()
    for d in dict.fromkeys(dirs):
        path = Path(d) / "mime/globs2"
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            parts = line.split(":")
            if line.startswith("#") or len(parts) < 3 or PREFIX in parts[1]:
                continue
            if "cs" in parts[3:]:  # case-sensitive: "*.C" is C++ but "*.c" is C
                sensitive.add((parts[1], parts[2]))
                continue
            if parts[2] != parts[2].lower() and (parts[1], parts[2]) in sensitive:
                continue
            types = found[parts[2].lower()]
            types[parts[1]] = max(int(parts[0]), types.get(parts[1], 0))
    return {g: sorted(t, key=lambda m: -t[m]) for g, t in found.items()}


def data_dirs():
    system = (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    return [Path(d) for d in dict.fromkeys([str(DATA), *system]) if d]


def theme_chain(name):
    """[{names of the file type icons}] for a theme and all it inherits from."""
    roots = [HOME / ".icons", *(d / "icons" for d in data_dirs())]
    chain, queue, seen = [], [name, "Adwaita", "hicolor"], set()
    while queue:
        theme = queue.pop(0)
        if theme in seen or theme == NAME:
            continue
        seen.add(theme)
        found, inherits = set(), []
        for root in (r / theme for r in roots):
            for folder, _, files in os.walk(root):
                if "mimetypes" in Path(folder).relative_to(root).parts:
                    found.update(re.sub(r"\.(svg|png|xpm)$", "", f)
                                 for f in files if "-symbolic." not in f)
            index = root / "index.theme"
            if index.is_file() and not inherits:
                m = re.search(r"^Inherits\s*=\s*(.+)$", index.read_text(errors="replace"), re.M)
                inherits = [t.strip() for t in m[1].split(",") if t.strip()] if m else []
        chain.append(found)
        queue = [t for t in inherits if t != "hicolor"] + queue
    return chain


def covered_check(base):
    """Return a function telling whether GNOME already has a proper icon for a type."""
    chain, special, generic = theme_chain(base), {}, {}
    for d in reversed(data_dirs()):
        for table, filename in ((special, "icons"), (generic, "generic-icons")):
            path = d / "mime" / filename
            if path.is_file():
                table.update(line.split(":", 1) for line in path.read_text().splitlines()
                             if ":" in line and PREFIX not in line)

    def covered(mime):
        # The same lookup order GTK uses.
        names = [special.get(mime), mime.replace("/", "-"), generic.get(mime),
                 mime.split("/")[0] + "-x-generic"]
        for icons in chain:
            for n in names:
                if n in icons:
                    return n not in PLACEHOLDERS
        return False
    return covered


def plan(exts, names, globs, covered):
    """Decide which icon each MIME type gets, and which new types are needed."""
    def types_for(ext):
        if ext in TYPESCRIPT:
            return [t for t in globs.get("*." + ext, []) if "typescript" in t]
        return globs.get("*." + ext, [])

    # Several extensions can share a type. Pick the best icon for the type; the
    # extensions that disagree get a type of their own.
    # Types GNOME already has an icon for are left alone.
    votes = defaultdict(dict)
    for ext, icon in exts.items():
        for mime in types_for(ext):
            if not covered(mime):
                votes[mime][ext] = icon
    icons = {}
    for mime, by_ext in votes.items():
        tail = re.sub(r"^(x-|vnd\.)", "", mime.split("/")[1])
        if mime == "text/plain":
            if "txt" in by_ext:
                icons[mime] = by_ext["txt"]
        elif tail in by_ext:
            icons[mime] = by_ext[tail]
        elif re.sub(r"src$", "", tail) in by_ext:  # text/x-csrc is ".c"
            icons[mime] = by_ext[re.sub(r"src$", "", tail)]
        else:
            icons[mime] = Counter(by_ext.values()).most_common(1)[0][0]

    new = defaultdict(list)  # (icon, parent type) -> [(glob, weight)]
    for ext, icon in exts.items():
        mimes = types_for(ext)
        if mimes and icons.get(mimes[0]) == icon:
            continue
        if mimes and covered(mimes[0]):
            continue
        parent = mimes[0] if mimes else None
        if not parent and "." in ext:  # e.g. "d.ts": inherit from "ts"
            parent = next(iter(types_for(ext.rsplit(".", 1)[1])), None)
            if parent and covered(parent):
                continue
        weight = 80 if "." in ext else 70 if "*." + ext in globs else 50
        new[icon, parent or "text/plain"].append(("*." + ext, weight))
    for name, icon in names.items():
        mimes = globs.get(name) or []
        for i, c in enumerate(name):  # longest known suffix
            if not mimes and c == ".":
                mimes = types_for(name[i + 1:])
        if mimes and (icons.get(mimes[0]) == icon or covered(mimes[0])):
            continue
        new[icon, mimes[0] if mimes else "text/plain"].append((name, 80))
    return icons, new


def install(args):
    extensions = find_extensions(args.vscode_dir)
    themes = {t["id"]: (t.get("label", t["id"]), d / t["path"])
              for d, c in extensions for t in c.get("iconThemes") or []
              if t.get("id") and t.get("path") and (d / t["path"]).is_file()}
    if not themes:
        sys.exit("Could not find VS Code. Point to its folder with --vscode-dir DIR\n"
                 "(the folder that contains 'extensions' or 'resources').")
    wanted = args.theme or wanted_theme()
    if args.list:
        for theme_id, (label, _) in sorted(themes.items()):
            print(f"{'*' if theme_id == wanted else ' '} {theme_id}")
        return
    if wanted not in themes:
        sys.exit(f"Icon theme '{wanted}' was not found. Available: {', '.join(sorted(themes))}")

    light = args.light or (not args.dark and "dark" not in run(
        "gsettings", "get", "org.gnome.desktop.interface", "color-scheme"))
    theme_json = themes[wanted][1]
    defs, fonts, exts, names = read_theme(theme_json, light, extensions)
    writer = IconWriter(theme_json, defs, fonts)
    rendered = {i: writer.render(i) for i in {*exts.values(), *names.values()}}
    exts = {k: v for k, v in exts.items() if rendered[v]}
    names = {k: v for k, v in names.items() if rendered[v]}

    state = THEME_DIR / "previous-theme"
    base = current_icon_theme()
    if base == NAME or not base:
        base = state.read_text().strip() if state.is_file() else "Adwaita"
    icons, new = plan(exts, names, system_globs(),
                      (lambda mime: False) if args.all else covered_check(base))

    if args.dry_run:
        print(f"VS Code icon theme:  {wanted} ({'light' if light else 'dark'} variant)\n"
              f"  read from:         {theme_json}\n"
              f"Current GNOME theme: {base} (used for everything else, restored by --uninstall)\n\n"
              f"Existing file types that would get a VS Code icon ({len(icons)}):")
        print("  " + "\n  ".join(sorted(icons)))
        patterns = sorted(p for ps in new.values() for p, _ in ps)
        print(f"\nFile names that would get a new type and icon ({len(patterns)}):")
        print("  " + " ".join(patterns))
        print(f"\nWould create:\n  {THEME_DIR}/\n  {MIME_XML}\n"
              f"Would refresh the index files in:\n  {MIME_DIR}/\n"
              f"Would set the icon theme to {NAME}.\n\nNothing was changed.")
        return

    shutil.rmtree(THEME_DIR, ignore_errors=True)
    THEME_DIR.mkdir(parents=True)
    state.write_text(base + "\n")  # first, so that --uninstall always knows
    dirs = {".svg": THEME_DIR / "scalable/mimetypes", ".png": THEME_DIR / "128x128/mimetypes"}
    for d in dirs.values():
        d.mkdir(parents=True)

    def write_icon(mime, icon):
        suffix, content = rendered[icon]
        (dirs[suffix] / (mime.replace("/", "-") + suffix)).write_bytes(content)

    for mime, icon in icons.items():
        write_icon(mime, icon)
    xml, used = [], set()
    for (icon, parent), patterns in sorted(new.items()):
        slug = re.sub(r"[^a-z0-9]+", "-", icon.lower()).strip("-") or "icon"
        slug = re.sub(r"-light$", "", slug)
        mime, n = f"text/{PREFIX}{slug}", 2
        while mime in used:
            mime, n = f"text/{PREFIX}{slug}-{n}", n + 1
        used.add(mime)
        write_icon(mime, icon)
        label = slug.replace("-", " ").capitalize() + " file"
        xml.append(f"  <mime-type type={quoteattr(mime)}>\n"
                   f"    <comment>{escape(label)}</comment>\n"
                   f"    <sub-class-of type={quoteattr(parent)}/>")
        xml += [f"    <glob pattern={quoteattr(p)} weight=\"{w}\"/>" for p, w in patterns]
        xml.append("  </mime-type>")

    (THEME_DIR / "index.theme").write_text(
        f"[Icon Theme]\nName={NAME}\nComment=VS Code file icons ({wanted})\n"
        f"Inherits={','.join(dict.fromkeys([base, 'Adwaita', 'hicolor']))}\n"
        "Directories=scalable/mimetypes,128x128/mimetypes\n\n"
        "[scalable/mimetypes]\nContext=MimeTypes\nSize=64\nMinSize=8\nMaxSize=512\nType=Scalable\n\n"
        "[128x128/mimetypes]\nContext=MimeTypes\nSize=128\nMinSize=8\nMaxSize=512\nType=Scalable\n")
    MIME_XML.parent.mkdir(parents=True, exist_ok=True)
    MIME_XML.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<mime-info xmlns="http://www.freedesktop.org/standards/shared-mime-info">\n'
        + "\n".join(xml) + "\n</mime-info>\n", encoding="utf-8")
    subprocess.run(["update-mime-database", str(MIME_DIR)], check=True)
    set_icon_theme(base)  # switching away and back makes running apps reload
    set_icon_theme(NAME)
    print(f"Installed '{wanted}' ({'light' if light else 'dark'} variant).\n"
          "Now run: nautilus -q   and open Files again.")


def uninstall():
    state = THEME_DIR / "previous-theme"
    base = state.read_text().strip() if state.is_file() else "Adwaita"
    if current_icon_theme() == NAME:
        restore_icon_theme(base)
    shutil.rmtree(THEME_DIR, ignore_errors=True)
    if MIME_XML.exists():
        MIME_XML.unlink()
        subprocess.run(["update-mime-database", str(MIME_DIR)], check=True)
    print("Removed. Run: nautilus -q   and open Files again.")


def main():
    p = argparse.ArgumentParser(description="Use your VS Code file icons in GNOME Files.")
    p.add_argument("--theme", metavar="ID", help="icon theme to use (default: VS Code's current one)")
    p.add_argument("--list", action="store_true", help="list the installed VS Code icon themes")
    p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    p.add_argument("--all", action="store_true",
                   help="also replace icons GNOME already has (HTML, images, archives...)")
    p.add_argument("--vscode-dir", metavar="DIR", help="where VS Code is installed, if not found")
    variant = p.add_mutually_exclusive_group()
    variant.add_argument("--light", action="store_true", help="colors for a light background")
    variant.add_argument("--dark", action="store_true", help="colors for a dark background")
    p.add_argument("--uninstall", action="store_true", help="remove everything this script added")
    args = p.parse_args()
    if os.geteuid() == 0 and not os.environ.get("VSCICON_ALLOW_ROOT"):
        sys.exit("Run this as your normal user, without sudo.")
    uninstall() if args.uninstall else install(args)


if __name__ == "__main__":
    main()
