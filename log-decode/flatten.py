import re, sys

src, dst = sys.argv[1], sys.argv[2]
out = []
with open(src, 'r', encoding='utf-8', errors='replace') as f:
    data = f.read()
for blk in data.split('\f'):
    lines = blk.split('\n')
    if not lines:
        continue
    m = re.match(r'^\S+ (\d\d:\d\d:\d\d\.\d{3})\]:\s+([A-Z]) (\S+)', lines[0])
    if not m:
        continue
    ts = f"{m.group(1)} {m.group(2)}"
    body = [l.rstrip('\r') for l in lines[1:]]
    if body and body[0].startswith('Thread:'):
        body = body[1:]
    if not body:
        continue
    tg, _, first = body[0].partition('\t')
    msg = ' | '.join(x.strip() for x in [first] + body[1:] if x.strip())
    out.append(f"{ts}\t{tg.strip()}\t{msg}")
with open(dst, 'w', encoding='utf-8') as w:
    w.write('\n'.join(out))
print(len(out), 'entries')
