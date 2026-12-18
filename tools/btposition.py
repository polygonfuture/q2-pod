"""Add AVRCP position notifications to the pinned V1.39 daemon."""
import struct

def patch_position(out, daemon):
    from build import FLAGS, ROOT, check, run, segments
    obj = out/'btposition.o'
    run('clang', *[f for f in FLAGS if f not in ('-mno-abicalls', '-G0', '-fno-pic')],
        '-fPIC', '-mabicalls', '-mnan=2008', '-mabs=2008', '-c', ROOT/'patch/btposition.c', '-o', obj)
    payload = bytearray()
    for name, start in [('disconnect', 0), ('subscribe', 0x100), ('tick', 0x500), ('change', 0x900)]:
        path = out/(name + '.bin')
        check('.rel.' + name not in run('readelf', '-rW', obj), name + ' needs relocation')
        run('llvm-objcopy', '-O', 'binary', '--only-section=.' + name, obj, path)
        code = path.read_bytes()
        check(0 < len(code) <= 1024 and len(payload) <= start, 'position hook size')
        payload.extend(bytes(start-len(payload)) + code)
    data = bytearray(daemon)
    header, ph = segments(data)[-1]
    check(ph[0] == 0 and len(data) < 0x14e420, 'position RX segment')
    struct.pack_into('<8I', data, header, 1, 0x14e420, 0x14e420, 0x14e420,
                     len(payload), len(payload), 5, 65536)
    # In the unused tail of the replaced browsing handler call change(session, event)
    # before stock checks the event mask. Preserve the loop's gp and return address.
    dispatch = [
        0x27bdffe0, 0xafbf001c, 0xafbc0018,  # frame, ra, gp
        0x3c190001, 0x033cc821, 0x27390900,  # t9 = gp + 0x10900
        0x02202025, 0x0320f809, 0x02c02825,  # jalr with s1, s6
        0x8fbc0018, 0x8fbf001c, 0x27bd0020,
        0x03e00008, 0x9622002e,              # displaced lhu v0,0x2e(s1)
    ]
    struct.pack_into('<14I', data, 0x3c260, *dispatch)
    # V1.39 relocates the handler table entry. The teardown call uses gp + 65536.
    for offset, old, new in [
            (0x11f6dc, 0x38c14, 0x14e520),
            (0x3d0bc, 0x24040044, 0x2404005c),  # g_malloc0, 24 extra bytes
            (0x3d114, 0x8f998548, 0x3c190001),  # lui t9,1
            (0x3d118, 0x27399350, 0x033cc821),  # addu t9,t9,gp
            (0x3d11c, 0x0411f08c, 0x0320f809),  # jalr t9
            (0x3e930, 0x8e110000, 0x04110000 | (((0x3c260 - 0x3e934) // 4) & 65535)),
            (0x3e934, 0x9622002e, 0x8e110000),  # move lw s1 into delay slot
            (0x3d474, 0x34440106, 0x34440126),  # capability masks
            (0x3d488, 0x34422106, 0x34422126)]:
        check(struct.unpack_from('<I', data, offset)[0] == old, 'position hook mismatch')
        struct.pack_into('<I', data, offset, new)
    return bytes(data).ljust(0x14e420, b'\0') + payload
