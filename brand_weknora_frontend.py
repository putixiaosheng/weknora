#!/usr/bin/env python3
"""WeKnora frontend UI rebranding, with preview, safe edits, backups and audit.

Usage (from project root):
  python3 brand_weknora_frontend.py --brand '我的知识平台'
  python3 brand_weknora_frontend.py --brand '我的知识平台' --apply
  python3 brand_weknora_frontend.py --restore latest

This does not alter lowercase internal identifiers, filenames, URLs, APIs or assets.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
import sys
from pathlib import Path

# Standalone display name only; do not alter weknora:*, weknora_*, URL/path,
# window.WeKnora, WeKnoraCloud, WeKnoraClient, CLI binary 'weknora', etc.
BRAND = re.compile(r'(?<![A-Za-z0-9_./:@-])WeKnora(?![A-Za-z0-9_./:@-])', re.IGNORECASE)
BRAND_CASED = re.compile(r'(?<![A-Za-z0-9_./:@-])WeKnora(?![A-Za-z0-9_./:@-])')
ANY = re.compile(r'weknora', re.IGNORECASE)
UI_ATTRS = {
    'title', 'alt', 'aria-label', 'aria-description', 'placeholder', 'label',
    'description', 'content', 'data-title', 'data-label', 'data-placeholder',
}
SKIP_DIRS = {'node_modules', 'dist', 'dist-ssr', 'coverage', '.git', '__tests__', '__snapshots__'}
SCAN_SUFFIXES = {'.vue', '.ts', '.tsx', '.js', '.jsx', '.mjs', '.html', '.svg', '.json', '.css', '.less'}
EDIT_SUFFIXES = {'.vue', '.ts', '.tsx', '.js', '.jsx', '.html', '.svg'}


def replace_name(s: str, new: str) -> str:
    return BRAND.sub(lambda _m: new, s)


def quote_spans(src: str):
    """Yield JavaScript/TypeScript string literal contents, skipping comments.

    Template literals containing expressions are skipped to avoid touching code.
    """
    i, n = 0, len(src)
    while i < n:
        if src.startswith('//', i):
            j = src.find('\n', i + 2)
            i = n if j < 0 else j + 1
            continue
        if src.startswith('/*', i):
            j = src.find('*/', i + 2)
            i = n if j < 0 else j + 2
            continue
        q = src[i]
        if q not in ('"', "'", '`'):
            i += 1
            continue
        start = i + 1
        i = start
        while i < n:
            if src[i] == '\\':
                i += 2
            elif src[i] == q:
                break
            else:
                i += 1
        if i >= n:
            return
        end = i
        s = src[start:end]
        if not (q == '`' and '${' in s):
            # Exclude object keys and property labels, never change object schema.
            after = src[end + 1:end + 150].lstrip()
            if not after.startswith(':') or re.search(r'\?\s*$', src[max(0, start - 200):start - 1]):
                yield (start, end, s)
        i += 1


def js_rewrite(src: str, brand: str) -> str:
    spans = list(quote_spans(src))
    for start, end, value in reversed(spans):
        # Only canonical WeKnora in JS/TS literals. Lowercase 'weknora'
        # is used by CLI profiles, storage keys and protocol IDs.
        if not BRAND_CASED.search(value):
            continue
        candidate = BRAND_CASED.sub(lambda _m: brand, value)
        if candidate != value:
            src = src[:start] + candidate + src[end:]
    return src


TAG = re.compile(r"<!--.*?-->|\{\{.*?\}\}|<(?:[^>\"']|\"[^\"]*\"|'[^']*')*>", re.S)
ATTR = re.compile(r'(?P<before>\s)(?P<key>[\w:@.\-]+)(?P<eq>\s*=\s*)(?P<q>["\'])(?P<value>.*?)(?P=q)', re.S)


def html_rewrite(fragment: str, brand: str, *, head_only: bool = False) -> str:
    """Handle rendered text and static UI attributes, never JS directives.

    head_only=True touches only title and meta description, not inline JS.
    """
    if head_only:
        fragment = re.sub(
            r'(?is)(<title\b[^>]*>)(.*?)(</title>)',
            lambda m: m[1] + replace_name(m[2], brand) + m[3], fragment,
        )
        # Meta tags only, not storage keys in inline scripts.
        meta_pat = re.compile(r'<meta\b[^>]*>', re.I | re.S)
        def rewrite_meta(m):
            tag = m.group(0)
            if not re.search(r'\b(?:name|property)\s*=\s*["\'](?:description|application-name|og:title|og:description|twitter:title)["\']', tag, re.I):
                return tag
            return ATTR.sub(lambda a: a[0][:len(a[1])] + a[2] + a[3] + a[4] + replace_name(a['value'], brand) + a['q']
                            if a['key'].lower() == 'content' else a[0], tag)
        return meta_pat.sub(rewrite_meta, fragment)

    result = []
    pos = 0
    for m in TAG.finditer(fragment):
        text_piece = fragment[pos:m.start()]
        result.append(replace_name(text_piece, brand))
        tag = m.group(0)
        if tag.startswith('<!--'):
            result.append(tag)
        elif tag.startswith('{{'):
            # {{ 'WeKnora' }} is visible, but {{ WeKnora }} is a variable.
            result.append('{{' + js_rewrite(tag[2:-2], brand) + '}}')
        else:
            def repl_attr(a):
                key = a['key']
                if key in UI_ATTRS:
                    val = replace_name(a['value'], brand)
                elif key.startswith(':') and key[1:] in UI_ATTRS:
                    # :title="'WeKnora'" and :aria-label="condition ? 'WeKnora' : ..."
                    # are Vue expressions: modify quoted values only, not identifiers.
                    val = js_rewrite(a['value'], brand)
                elif key.startswith('v-bind:') and key[7:] in UI_ATTRS:
                    val = js_rewrite(a['value'], brand)
                else:
                    return a[0]
                return a['before'] + key + a['eq'] + a['q'] + val + a['q']
            result.append(ATTR.sub(repl_attr, tag))
        pos = m.end()
    result.append(replace_name(fragment[pos:], brand))
    return ''.join(result)


SCRIPT = re.compile(r'(<script\b[^>]*>)(.*?)(</script\s*>)', re.I | re.S)
# A Vue SFC's outer template is usually at column 0. Inner slot templates are indented.
OUTER_TEMPLATE = re.compile(r'(?ms)^(<template(?:\s[^>]*)?>\s*\n?)(.*?)(^</template>\s*$)')


def rewrite(path: Path, original: str, brand: str) -> str:
    rel = path.as_posix()
    if path.suffix == '.html':
        return html_rewrite(original, brand, head_only=True)
    if path.suffix == '.svg':
        # SVG titles and text elements only. Do not touch IDs, path data or hrefs.
        return re.sub(r'(?is)(<(?:title|text|tspan)\b[^>]*>)([^<>]*)(</(?:title|text|tspan)>)',
                      lambda m: m[1] + replace_name(m[2], brand) + m[3], original)
    if path.suffix == '.vue':
        out = original
        # Strings in Vue scripts (hardcoded labels, name constants, etc.)
        out = SCRIPT.sub(lambda m: m[1] + js_rewrite(m[2], brand) + m[3], out)
        out = OUTER_TEMPLATE.sub(lambda m: m[1] + html_rewrite(m[2], brand) + m[3], out)
        return out
    if path.suffix in ('.ts', '.tsx', '.js', '.jsx'):
        # Production embed widget public API/console prefixes must stay stable.
        if '/public/weknora-widget.js' in rel:
            return original
        return js_rewrite(original, brand)
    return original


def discover(frontend: Path):
    for path in sorted(frontend.rglob('*')):
        if not path.is_file() or path.suffix not in SCAN_SUFFIXES:
            continue
        if any(p in SKIP_DIRS for p in path.relative_to(frontend).parts):
            continue
        if '.test.' in path.name or '.spec.' in path.name or path.name.endswith('.d.ts'):
            continue
        if path.stat().st_size > 2_000_000:
            continue
        yield path


def restore(root: Path, ref: str) -> int:
    base = root / '.brand-backups'
    if ref == 'latest':
        dirs = sorted(p for p in base.glob('*') if p.is_dir() and (p / 'manifest.json').exists()) if base.exists() else []
        if not dirs:
            print('没有可用备份', file=sys.stderr)
            return 1
        folder = dirs[-1]
    else:
        folder = base / ref
    manifest = folder / 'manifest.json'
    if not manifest.is_file():
        print(f'备份不存在：{manifest}', file=sys.stderr)
        return 1
    changed = json.loads(manifest.read_text(encoding='utf-8'))['files']
    for rel in changed:
        relp = Path(rel)
        if relp.is_absolute() or '..' in relp.parts or not rel.startswith('frontend/'):
            raise ValueError('备份清单包含不安全路径')
        src = folder / relp
        dest = root / relp
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        print('RESTORED', rel)
    print(f'已恢复 {len(changed)} 个源文件；镜像需另行重新构建。')
    return 0


def main():
    ap = argparse.ArgumentParser(description='WeKnora 前端可见品牌文字替换工具（默认只预览）')
    ap.add_argument('--root', default='.', help='WeKnora 项目根目录')
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument('--brand', help='新品牌名，例如「我的知识平台」')
    group.add_argument('--restore', metavar='BACKUP', help='恢复备份；支持 latest')
    ap.add_argument('--apply', action='store_true', help='实际写入文件，自动备份')
    args = ap.parse_args()
    root = Path(args.root).expanduser().resolve()
    frontend = root / 'frontend'
    if not frontend.is_dir():
        ap.error(f'找不到 {frontend}，请从 WeKnora 项目根目录运行')
    if args.restore:
        return restore(root, args.restore)
    brand = args.brand.strip()
    if not brand or len(brand) > 48 or ANY.search(brand) or re.search(r'[\r\n\\\'"`$<>{}&]', brand):
        ap.error('品牌名必须为 1~48 字符，且不能包含引号、换行、反斜杠、$、{}、<>、& 或 WeKnora')

    changed = {}
    results = []
    original_lines = 0
    eligible = 0
    for path in discover(frontend):
        try:
            raw = path.read_bytes()
            original = raw.decode('utf-8')
        except (OSError, UnicodeDecodeError):
            continue
        if not ANY.search(original):
            continue
        eligible += 1
        updated = rewrite(path, original, brand) if path.suffix in EDIT_SUFFIXES else original
        rel = path.relative_to(root).as_posix()
        if updated != original:
            changed[rel] = (raw, updated.encode('utf-8'))
        a, b = original.splitlines(), updated.splitlines()
        for line_no, old in enumerate(a, start=1):
            if not ANY.search(old):
                continue
            original_lines += 1
            new = b[line_no - 1] if line_no <= len(b) else ''
            status = 'CHANGED' if old != new else 'REVIEW'
            if old != new and ANY.search(new):
                status = 'CHANGED+REVIEW'
            results.append({'file': rel, 'line': line_no, 'status': status,
                            'before': old.strip()[:400], 'after': new.strip()[:400]})

    timestamp = dt.datetime.now().strftime('%Y%m%d_%H%M%S')
    report_dir = root / '.brand-reports'
    report_dir.mkdir(exist_ok=True)
    report_file = report_dir / f'{timestamp}_{"apply" if args.apply else "preview"}.tsv'
    def clean(x): return str(x).replace('\t', '  ').replace('\n', ' ')
    with report_file.open('w', encoding='utf-8') as fh:
        fh.write('status\tfile\tline\tbefore\tafter\n')
        for r in results:
            fh.write('\t'.join(clean(r[k]) for k in ('status', 'file', 'line', 'before', 'after')) + '\n')
    print(f'扫描命中文件：{eligible}，相关代码行：{original_lines}')
    print(f'将修改文件：{len(changed)}，具体清单：{report_file}')
    print(f'仍有 WeKnora 技术引用/待复核的行：{sum(1 for r in results if "REVIEW" in r["status"])}')
    shown = 0
    for r in results:
        if r['status'].startswith('CHANGED') and shown < 30:
            print(f'  {r["file"]}:{r["line"]}  {r["before"][:76]}')
            shown += 1
    if sum(r['status'].startswith('CHANGED') for r in results) > shown:
        print('  ...更多明细请查看 TSV 报告')
    if not args.apply:
        print('\n预览模式：没有修改源文件。检查报告后使用 --apply 执行。')
        return 0
    if not changed:
        print('没有需要修改的文件。')
        return 0
    backup = root / '.brand-backups' / timestamp
    for rel, (raw, _new) in changed.items():
        dest = backup / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    (backup / 'manifest.json').write_text(json.dumps({'brand': brand, 'files': sorted(changed)}, ensure_ascii=False, indent=2), encoding='utf-8')
    for rel, (_raw, new) in changed.items():
        (root / rel).write_bytes(new)
    print(f'已修改 {len(changed)} 个文件；备份：{backup}')
    print('下一步：git diff --check && 检查变更，再重新构建 frontend。')
    return 0


if __name__ == '__main__':
    sys.exit(main())

