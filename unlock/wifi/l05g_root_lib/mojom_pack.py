
def type_size_align(t):
    t = t.strip()
    nullable = t.endswith('?')
    base = t[:-1] if nullable else t
    if base == 'bool': return 1, 1
    if base in ('int8', 'uint8'): return 1, 1
    if base in ('int16', 'uint16'): return 2, 2
    if base in ('int32', 'uint32', 'float'): return 4, 4
    if base in ('int64', 'uint64', 'double'): return 8, 8
    if base in ENUMS: return 4, 4
    if base == 'string' or base.startswith('array<') or base.startswith('map<'): return 8, 8
    if base.startswith('pending_receiver<') or base.startswith('handle<'): return 4, 4
    if base.startswith('pending_associated_receiver<'): return 4, 4
    if base.startswith('pending_remote<') or base.startswith('pending_associated_remote<'): return 8, 4
    if base in STRUCTS: return 8, 8
    if base in UNIONS: return 16, 8
    raise ValueError('unknown type ' + t)

ENUMS = {'DataElementType', 'URLRequestReferrerPolicy', 'RequestPriority', 'CorsPreflightPolicy', 'RequestMode', 'CredentialsMode', 'RedirectMode', 'RequestDestination'}
STRUCTS = {'url.mojom.Url', 'SiteForCookies', 'url.mojom.Origin', 'HttpRequestHeaders', 'mojo_base.mojom.FilePath', 'mojo_base.mojom.File', 'mojo_base.mojom.Time', 'TrustedUrlRequestParams', 'url.mojom.Url', 'mojo_base.mojom.UnguessableToken', 'IsolationInfo', 'TrustTokenParams', 'URLRequestBody', 'DataElement'}
UNIONS = set()

def pack_fields(fields):
    # fields: list of (name, type)
    pf = []
    for idx, (name, t) in enumerate(fields):
        sz, al = type_size_align(t)
        pf.append({'name': name, 'type': t, 'index': idx, 'ordinal': idx, 'size': sz, 'align': al, 'offset': None, 'bit': None})
    # all min_version = 0 (no [MinVersion] on our fields; check mojom just in case)
    dst = []
    first = pf[0]
    first['offset'] = 0; first['bit'] = 0
    dst.append(first)
    def get_off(field, last):
        if field['type'] == 'bool' and last['type'] == 'bool' and last['bit'] < 7:
            return last['offset'], last['bit'] + 1
        off = last['offset'] + last['size']
        pad = (field['align'] - (off % field['align'])) % field['align']
        return off + pad, 0
    for src in pf[1:]:
        last = dst[0]
        placed = False
        for i in range(1, len(dst)):
            nxt = dst[i]
            off, bit = get_off(src, last)
            if off + src['size'] <= nxt['offset']:
                src['offset'] = off; src['bit'] = bit
                dst.insert(i, src)
                placed = True
                break
            last = nxt
        if not placed:
            off, bit = get_off(src, last)
            src['offset'] = off; src['bit'] = bit
            dst.append(src)
    last = dst[-1] if dst else None
    if last:
        po = last['offset'] + last['size']
        payload = po + ((8 - (po % 8)) % 8)
    else:
        payload = 0
    return 8 + payload, sorted(dst, key=lambda f: f['offset']), pf

