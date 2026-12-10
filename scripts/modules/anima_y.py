"""Reader for Anima .y people files (a zip holding OGRE .mesh/.skeleton data and textures).

Pure Python (struct only) so it can be tested outside Blender. Blender-side building lives in
viz_people.py.
"""
import struct
import zipfile
import xml.etree.ElementTree as ET

# OGRE vertex element types and semantics (OGRE 1.10 numbering).
_VET = {0: ("f", 1), 1: ("f", 2), 2: ("f", 3), 3: ("f", 4), 4: ("B", 4), 5: ("h", 1), 6: ("h", 2),
        7: ("h", 3), 8: ("h", 4), 9: ("B", 4), 10: ("B", 4), 11: ("B", 4)}
SEM_POSITION, SEM_WEIGHTS, SEM_INDICES, SEM_NORMAL, SEM_TEXCOORD = 1, 2, 3, 4, 7


class Reader:
    def __init__(self, data, pos=0):
        self.b, self.i = data, pos

    def u16(self):
        v = struct.unpack_from("<H", self.b, self.i)[0]; self.i += 2; return v

    def u32(self):
        v = struct.unpack_from("<I", self.b, self.i)[0]; self.i += 4; return v

    def f32(self, n=1):
        v = struct.unpack_from("<%df" % n, self.b, self.i); self.i += 4 * n
        return v if n > 1 else v[0]

    def bool(self):
        v = self.b[self.i] != 0; self.i += 1; return v

    def string(self):
        j = self.b.index(b"\n", self.i); s = self.b[self.i:j].decode("utf-8", "replace"); self.i = j + 1; return s

    def chunk(self):
        if self.i + 6 > len(self.b):
            return None, 0
        cid, ln = struct.unpack_from("<HI", self.b, self.i); self.i += 6; return cid, ln

    def header(self):
        if self.u16() != 0x1000:
            raise ValueError("not an OGRE file")
        return self.string()


class Geometry:
    def __init__(self):
        self.count = 0
        self.elements = []   # (source, type, semantic, offset, index)
        self.buffers = {}    # bind index -> (vertex size, bytes)

    def read(self, r, end):
        self.count = r.u32()
        bind = vsize = 0
        while r.i < end:
            cid, ln = r.chunk(); start = r.i - 6
            if cid == 0x5100:          # declaration: its elements follow as child chunks
                continue
            if cid == 0x5110:
                self.elements.append(struct.unpack_from("<5H", r.b, r.i))
            elif cid == 0x5200:        # buffer header, data follows as a child chunk
                bind, vsize = r.u16(), r.u16(); continue
            elif cid == 0x5210:
                self.buffers[bind] = (vsize, r.b[r.i:start + ln])
            r.i = start + ln

    def attribute(self, semantic, index=0):
        for src, typ, sem, off, idx in self.elements:
            if sem == semantic and idx == index:
                fmt, comps = _VET[typ]
                vsize, data = self.buffers[src]
                st = struct.Struct("<%d%s" % (comps, fmt))
                return [st.unpack_from(data, v * vsize + off) for v in range(self.count)]
        return None


class SubMesh:
    def __init__(self):
        self.material = ""
        self.shared = True
        self.indices = []
        self.geometry = None
        self.weights = []    # (vertex, bone, weight)
        self.name = ""


class Mesh:
    def __init__(self):
        self.version = ""
        self.shared = None
        self.submeshes = []
        self.skeleton = ""
        self.shared_weights = []

    @classmethod
    def parse(cls, data):
        m = cls(); r = Reader(data); m.version = r.header()
        cid, ln = r.chunk()
        if cid != 0x3000:
            raise ValueError("no mesh chunk")
        r.bool()  # skeletally animated
        end = len(data)
        while r.i < end:
            cid, ln = r.chunk()
            if cid is None:
                break
            start = r.i - 6
            if cid == 0x5000:
                m.shared = Geometry(); m.shared.read(r, start + ln)
            elif cid == 0x4000:
                m.submeshes.append(m._submesh(r, start + ln))
            elif cid == 0x6000:
                m.skeleton = r.string()
            elif cid == 0x7000:
                m.shared_weights.append((r.u32(), r.u16(), r.f32()))
            elif cid == 0xA000:
                m._names(r, start + ln)
            r.i = start + ln
        return m

    def _submesh(self, r, end):
        s = SubMesh(); s.material = r.string(); s.shared = r.bool()
        count = r.u32(); wide = r.bool()
        if count:
            fmt = "<%d%s" % (count, "I" if wide else "H")
            s.indices = list(struct.unpack_from(fmt, r.b, r.i)); r.i += count * (4 if wide else 2)
        while r.i < end:
            cid, ln = r.chunk(); start = r.i - 6
            if cid == 0x5000:
                s.geometry = Geometry(); s.geometry.read(r, start + ln)
            elif cid == 0x4100:
                s.weights.append((r.u32(), r.u16(), r.f32()))
            r.i = start + ln
        return s

    def _names(self, r, end):
        while r.i < end:
            cid, ln = r.chunk(); start = r.i - 6
            if cid == 0xA100:
                idx = r.u16(); name = r.string()
                if idx < len(self.submeshes):
                    self.submeshes[idx].name = name
            r.i = start + ln


class Bone:
    def __init__(self, name, handle, pos, rot, scale):
        self.name, self.handle, self.pos, self.rot, self.scale = name, handle, pos, rot, scale
        self.parent = None


class Animation:
    def __init__(self, name, length):
        self.name, self.length = name, length
        self.tracks = {}  # bone handle -> [(time, rot(w,x,y,z), trans, scale)]


class Skeleton:
    def __init__(self):
        self.bones = {}
        self.animations = []

    @classmethod
    def parse(cls, data):
        try:
            import _viz_people                   # the same reading, in C++ (Blender builds with it)
        except ImportError:
            _viz_people = None
        if _viz_people is not None and hasattr(_viz_people, "parse_skeleton"):
            bones, parents, anims = _viz_people.parse_skeleton(bytes(data))
            k = cls()
            for name, h, pos, rot, scale in bones:
                k.bones[h] = Bone(name, h, pos, rot, scale)
            for child, parent in parents:
                if child in k.bones:
                    k.bones[child].parent = parent
            for name, length, tracks in anims:
                a = Animation(name, length)
                a.tracks = tracks
                k.animations.append(a)
            return k
        return cls._parse_py(data)

    @classmethod
    def _parse_py(cls, data):
        k = cls(); r = Reader(data); r.header()
        anim = None; track = None
        while True:
            cid, ln = r.chunk()
            if cid is None:
                break
            if cid == 0x1010:
                r.u16()
            elif cid == 0x2000:
                name = r.string(); h = r.u16(); pos = r.f32(3); qx, qy, qz, qw = r.f32(4)
                scale = r.f32(3) if ln >= 48 else (1.0, 1.0, 1.0)
                k.bones[h] = Bone(name, h, pos, (qw, qx, qy, qz), scale)
            elif cid == 0x3000:
                child, parent = r.u16(), r.u16()
                if child in k.bones:
                    k.bones[child].parent = parent
            elif cid == 0x4000:
                anim = Animation(r.string(), r.f32()); k.animations.append(anim); track = None
            elif cid == 0x4010:
                r.string(); r.f32()
            elif cid == 0x4100:
                track = anim.tracks.setdefault(r.u16(), [])
            elif cid == 0x4110:
                t = r.f32(); qx, qy, qz, qw = r.f32(4); tr = r.f32(3)
                sc = r.f32(3) if ln >= 50 else (1.0, 1.0, 1.0)
                track.append((t, (qw, qx, qy, qz), tr, sc))
            elif cid == 0x5000:
                r.string(); r.f32()
            else:
                r.i += ln - 6
        return k


class YFile:
    """One .y file: kind, description, mesh, skeleton, textures, thumbnail."""

    def __init__(self, path):
        self.path = path
        self.zip = zipfile.ZipFile(path)
        self.names = self.zip.namelist()
        self.info = {}
        if "resource.xml" in self.names:
            root = ET.fromstring(self.zip.read("resource.xml"))
            self.info = dict(root.attrib)

    @property
    def kind(self):          # "Model" or "Clip" (motion), from resource.xml
        t = self.info.get("type", "")
        if t:
            return t
        return "Model" if self.mesh_name else "Clip"

    @property
    def description(self):
        return self.info.get("description", "")

    def _first(self, ext):
        return next((n for n in self.names if n.endswith(ext) and "/" not in n), None)

    @property
    def mesh_name(self):
        return self._first(".mesh")

    def mesh(self):
        n = self.mesh_name
        return Mesh.parse(self.zip.read(n)) if n else None

    def skeleton(self):
        n = self._first(".skeleton")
        return Skeleton.parse(self.zip.read(n)) if n else None

    def textures(self, size="render"):
        """Texture names in the folder for the given size (render, 2048, 1024, 512); falls back to the largest."""
        for s in (size, "render", "2048", "1024", "512"):
            t = [n for n in self.names if n.startswith(s + "/") and not n.endswith("/")]
            if t:
                return t
        return []

    def read(self, name):
        return self.zip.read(name)
