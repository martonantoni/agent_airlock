import tempfile
import unittest
import zipfile
from pathlib import Path
import qwen_exchange as q

class ExchangeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.host=self.root/"host";self.host.mkdir()
        self.stage=self.root/"stage";self.stage.mkdir()
        self.backup=self.root/"backup";self.backup.mkdir()
        self.rules=q.rules(["build/", "/rootonly/", "*.obj", "assets/temp/", "**/generated/"])
    def put(self,root,name,data):
        p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data);return p
    def test_patterns(self):
        for p in (".git/config","pixie/.git","a/build/a.cpp","a/x.obj","assets/temp/x","a/generated/x","rootonly/x"):
            self.assertTrue(q.excluded(p,False,self.rules),p)
        for p in ("a/rootonly/x","textures/new.png",".gitignore","assets/texture.png"):
            self.assertFalse(q.excluded(p,False,self.rules),p)
    def test_roundtrip(self):
        self.put(self.host,"a.cpp",b"old")
        self.put(self.host,"textures/new.png",b"texture")
        self.put(self.host,".git/config",b"secret")
        self.put(self.host,"pixie/.git",b"submodule metadata")
        self.put(self.host,"build/a.obj",b"binary")
        self.put(self.host,".gitignore",b"textures/")
        z=self.root/"out.zip"
        base=q.pack(self.host,z,self.rules)
        self.assertEqual(set(base),{"a.cpp","textures/new.png",".gitignore"})
        remote=q.unpack(z,self.stage,self.rules)
        self.assertEqual(base,remote)
        self.put(self.stage,"a.cpp",b"new")
        self.put(self.stage,"b.cpp",b"new file")
        remote["a.cpp"]=q.sha(self.stage/"a.cpp")
        remote["b.cpp"]=q.sha(self.stage/"b.cpp")
        rows=q.compare(self.host,remote,base,self.rules)
        self.assertEqual([(r[0],r[1]) for r in rows],[("a.cpp","Overwrite"),("b.cpp","Create")])
        q.apply_files(self.host,self.stage,rows,self.rules,self.backup)
        self.assertEqual((self.host/"a.cpp").read_bytes(),b"new")
        self.assertEqual((self.backup/"a.cpp").read_bytes(),b"old")
        self.assertEqual((self.host/"b.cpp").read_bytes(),b"new file")
    def test_conflict_and_recheck(self):
        p=self.put(self.host,"a.cpp",b"base")
        base={"a.cpp":q.sha(p)}
        self.put(self.host,"a.cpp",b"local")
        r=self.put(self.stage,"a.cpp",b"remote")
        rows=q.compare(self.host,{"a.cpp":q.sha(r)},base,self.rules)
        self.assertEqual(rows[0][1],"Conflict")
        self.put(self.host,"a.cpp",b"after preview")
        with self.assertRaises(ValueError):q.apply_files(self.host,self.stage,rows,self.rules,self.backup)
        self.assertEqual(p.read_bytes(),b"after preview")
    def test_unchanged_remote_and_missing(self):
        p=self.put(self.host,"a.cpp",b"base")
        base={"a.cpp":q.sha(p)}
        self.put(self.host,"a.cpp",b"local")
        self.assertEqual(q.compare(self.host,base,base,self.rules),[])
        self.assertEqual(q.compare(self.host,{},base,self.rules)[0][1],"Missing in VM (not applied)")
    def test_archive_rejects_bad_names(self):
        for name in ("../escape.cpp","C:/secret","a:stream","CON.txt","foo./x","a\\b"):
            z=self.root/"bad.zip"
            with zipfile.ZipFile(z,"w") as f:f.writestr(name,b"bad")
            with self.assertRaises(ValueError,msg=name):q.unpack(z,self.stage,self.rules)
    def test_archive_never_imports_git(self):
        z=self.root/"bad.zip"
        with zipfile.ZipFile(z,"w") as f:
            f.writestr(".git/config",b"bad")
            f.writestr("pixie/.git",b"bad")
            f.writestr("textures/new.png",b"ok")
        self.assertEqual(set(q.unpack(z,self.stage,self.rules)),{"textures/new.png"})
    def test_reparse(self):
        (self.host/"link").symlink_to(self.stage,target_is_directory=True)
        with self.assertRaises(ValueError):q.safe_dest(self.host,"link/x")
        with self.assertRaises(ValueError):list(q.scan(self.host,self.rules))

class SynchronizeTests(unittest.TestCase):
    @staticmethod
    def m(name, digest, time=100):
        return q.FileMeta(name,digest,10,time)

    def test_comparison_directions_and_baseline(self):
        m=self.m
        left={k:m(k,d) for k,d in {
            "host-only":"1","equal":"2","host-changed":"3","vm-changed":"4",
            "conflict":"5","same-time-different":"6"}.items()}
        right={k:m(k,d) for k,d in {
            "vm-only":"7","equal":"2","host-changed":"0","vm-changed":"8",
            "conflict":"9","same-time-different":"0"}.items()}
        base={"host-changed":"0","vm-changed":"4","conflict":"0"}
        rows=q.make_rows(left,right,base)
        self.assertEqual({k:r.action for k,r in rows.items()},{
            "host-only":"→","vm-only":"←","equal":"=","host-changed":"→",
            "vm-changed":"←","conflict":"≠","same-time-different":"≠"})
        q.remember(base,rows.values(),only_equal=True)
        self.assertEqual(base["equal"],"2")
        self.assertEqual(base["host-changed"],"0")
        q.remember(base,[rows["host-changed"],rows["vm-changed"]])
        self.assertEqual(base["host-changed"],"3")
        self.assertEqual(base["vm-changed"],"8")

    def test_timestamp_fallback(self):
        m=self.m
        left={"a":m("a","A",110),"b":m("b","B",100),"c":m("c","C",101)}
        right={"a":m("a","X",100),"b":m("b","Y",110),"c":m("c","Z",100)}
        self.assertEqual([r.action for r in q.make_rows(left,right,{}).values()],["→","←","≠"])

    def test_filter_and_context_menu(self):
        m=self.m
        rows=q.make_rows({"a":m("a","A"),"b":m("b","B"),"d":m("d","D")},
                         {"a":m("a","X"),"c":m("c","C"),"d":m("d","D")},{})
        self.assertEqual([r.name for r in q.visible_actions(rows,{"→"})],["b"])
        self.assertEqual([r.name for r in q.visible_actions(rows,{"←","≠","="})],["c"])
        self.assertEqual(q.mark_rows(rows,["a","b","d"],"←"),2)
        self.assertEqual([r.name for r in q.visible_actions(rows,{"←"})],["a","c","d"])
        self.assertEqual(q.mark_rows(rows,["a","c","d"],"≠"),3)
        self.assertEqual(rows["d"].action,"=")
        self.assertEqual(q.visible_actions(rows,{"←","≠","="}),[])
        self.assertEqual(q.mark_rows(rows,["a"],"→"),1)
        self.assertEqual([r.name for r in q.visible_actions(rows,{"→"})],["a","b"])

    def test_restore_calculated_direction(self):
        m=self.m
        left={"a":m("a","A",110),"b":m("b","B",100),"c":m("c","C",100)}
        right={"a":m("a","X",100),"b":m("b","Y",110),"c":m("c","C",100)}
        rows=q.make_rows(left,right,{})
        original={k:(r.action,r.reason) for k,r in rows.items()}
        q.mark_rows(rows,rows.keys(),"←")
        q.mark_rows(rows,rows.keys(),"≠")
        q.mark_rows(rows,rows.keys(),"restore")
        self.assertEqual({k:(r.action,r.reason) for k,r in rows.items()},original)

    def test_post_sync_verification_checks_expected_source(self):
        m=self.m
        left={"a":m("a","A",110),"b":m("b","B",100),"c":m("c","C",100)}
        right={"a":m("a","X",100),"b":m("b","Y",110),"c":m("c","Z",110)}
        base={"a":"X","b":"B","c":"C"}
        planned=list(q.make_rows(left,right,base).values())
        new_left={"a":m("a","A"),"b":m("b","Y"),"c":m("c","wrong")}
        new_right={"a":m("a","A"),"b":m("b","Y"),"c":m("c","wrong")}
        rows,failed=q.post_sync_rows(planned,new_left,new_right,base)
        self.assertEqual(failed,["c"])
        self.assertEqual({k:r.action for k,r in rows.items()},{"a":"=","b":"=","c":"≠"})
        self.assertEqual(base,{"a":"A","b":"Y","c":"C"})
        self.assertEqual(q.visible_actions(rows,{"←","→","≠"}),[])
        del new_left["c"];del new_right["c"]
        rows,failed=q.post_sync_rows(planned,new_left,new_right,base)
        self.assertEqual(failed,["c"])
        self.assertEqual(rows["c"].action,"≠")

    def test_stale_snapshot(self):
        m=self.m
        left={"a":m("a","A")}
        right={"a":m("a","B")}
        rows=q.make_rows(left,right,{})
        q.verify_snapshot(list(rows.values()),left,right)
        with self.assertRaisesRegex(ValueError,"Changed since comparison"):
            q.verify_snapshot(list(rows.values()),left,{"a":m("a","C")})
        with self.assertRaises(ValueError):
            q.verify_snapshot(list(rows.values()),{},right)

    def test_inventory_archive_metadata_and_selected_pack(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); host=root/"host";host.mkdir()
            stage=root/"stage";stage.mkdir()
            (host/"a.cpp").write_bytes(b"host")
            (host/"b.cpp").write_bytes(b"untouched")
            incoming=root/"vm.zip"
            with zipfile.ZipFile(incoming,"w") as z:
                z.writestr("a.cpp",b"remote")
                z.writestr("c.cpp",b"new")
                z.writestr(q.META_ENTRY,json.dumps({"a.cpp":1700000000123}))
            left=q.inventory(host,[])
            right=q.archive_inventory(incoming,stage,[])
            self.assertEqual(right["a.cpp"].mtime,1700000000.123)
            self.assertFalse((stage/q.META_ENTRY).exists())
            rows=q.make_rows(left,right,{"a.cpp":right["a.cpp"].digest})
            outgoing=root/"send.zip"
            q.pack_selected(host,outgoing,[rows["a.cpp"]],[])
            with zipfile.ZipFile(outgoing) as z:
                self.assertEqual(z.namelist(),["a.cpp",q.META_ENTRY])
                self.assertEqual(json.loads(z.read(q.META_ENTRY)),{"a.cpp":(host/"a.cpp").stat().st_mtime_ns//1_000_000})
                self.assertEqual(z.read("a.cpp"),b"host")
            (host/"a.cpp").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError,"Host changed"):
                q.pack_selected(host,root/"stale.zip",[rows["a.cpp"]],[])

    def test_preserve_timestamps_and_recopy_equal(self):
        import json
        import os
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); host=root/"host";host.mkdir()
            stage=root/"stage";stage.mkdir()
            name="texture_árvíz.png"
            p=host/name;p.write_bytes(b"texture")
            ns=1700000001123456789
            os.utime(p,ns=(ns,ns))
            archive=root/"host.zip"
            q.pack(host,archive,[])
            with zipfile.ZipFile(archive) as z:
                self.assertGreater(z.getinfo(name).date_time[0],1980)
                self.assertEqual(json.loads(z.read(q.META_ENTRY)),{name:p.stat().st_mtime_ns//1_000_000})
            right=q.archive_inventory(archive,stage,[])
            left=q.inventory(host,[])
            key=name.casefold()
            self.assertAlmostEqual(right[key].mtime,left[key].mtime,places=2)
            old=q.FileMeta(name,left[key].digest,left[key].size,315532800)
            rows=q.make_rows(left,{key:old},{})
            self.assertEqual(rows[key].action,"=")
            self.assertIn("different dates",rows[key].reason)
            self.assertEqual(q.mark_rows(rows,[key],"→"),1)
            picked=q.visible_actions(rows,{"→"})
            self.assertEqual(len(picked),1)
            q.pack_selected(host,root/"repair.zip",picked,[])
            with zipfile.ZipFile(root/"repair.zip") as z:
                self.assertEqual(json.loads(z.read(q.META_ENTRY)),{name:p.stat().st_mtime_ns//1_000_000})
                self.assertEqual(z.read(name),b"texture")

    def test_empty_guest_project(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); stage=root/"stage";stage.mkdir()
            archive=root/"empty.zip"
            with zipfile.ZipFile(archive,"w"):
                pass
            self.assertEqual(q.archive_inventory(archive,stage,[]),{})
            self.assertEqual(q.make_rows({"a":self.m("a","A")},{},{})["a"].action,"→")

class WorkerProtocolTests(unittest.TestCase):
    def test_partial_io(self):
        import io
        class Partial(io.BytesIO):
            def write(self, data):
                return super().write(data[:3])
            def read(self, size=-1):
                return super().read(min(size,2))
        pipe=Partial()
        data={"op":"retrieve","guest":r"C:\projects\test","rules":"[]"}
        q.write_frame(pipe,data)
        pipe.seek(0)
        self.assertEqual(q.read_frame(pipe),data)

    def test_two_transfers_and_close(self):
        import io
        import struct
        from unittest.mock import patch
        incoming=io.BytesIO()
        q.write_frame(incoming,{"ok":True})
        q.write_frame(incoming,{"ok":True,"size":4})
        incoming.write(b"test")
        q.write_frame(incoming,{"ok":True})
        incoming.seek(0)
        class Duplex:
            def __init__(self):
                self.out=io.BytesIO(); self.closed=False
            def read(self,n):return incoming.read(n)
            def write(self,b):return self.out.write(b)
            def close(self):self.closed=True
        worker=q.PersistentTransfer()
        pipe=Duplex(); worker.pipe=pipe; worker.vm="QwenDev"
        # start_worker must reuse the existing pipe: no actual process starts.
        with tempfile.TemporaryDirectory() as d:
            a=Path(d)/"send.zip";a.write_bytes(b"abc")
            b=Path(d)/"receive.zip"
            with patch.object(q.subprocess,"Popen",side_effect=AssertionError("unexpected worker startup")):
                worker.transfer("QwenDev",r"C:\projects\test",a,[],True)
                worker.transfer("QwenDev",r"C:\projects\test",b,[],False)
            self.assertEqual(b.read_bytes(),b"test")
            worker.close()
            self.assertTrue(pipe.closed)
            pipe.out.seek(0)
            self.assertEqual(q.read_frame(pipe.out)["op"],"send")
            self.assertEqual(pipe.out.read(3),b"abc")
            self.assertEqual(q.read_frame(pipe.out)["op"],"retrieve")
            self.assertEqual(q.read_frame(pipe.out)["op"],"close")

    def test_failed_transfer_keeps_worker(self):
        import io
        response=io.BytesIO()
        q.write_frame(response,{"ok":False,"error":"Guest directory missing"})
        response.seek(0)
        class Duplex:
            def read(self,n):return response.read(n)
            def write(self,b):return len(b)
        worker=q.PersistentTransfer()
        worker.pipe=Duplex();worker.vm="QwenDev"
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(q.TransferError,"Guest directory missing"):
                worker.transfer("QwenDev",r"C:\projects\test",Path(d)/"z.zip",[],False)
            self.assertIsNotNone(worker.pipe)

if __name__=="__main__":unittest.main()
