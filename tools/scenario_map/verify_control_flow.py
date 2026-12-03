"""Audit the delivered HTML against the Git tree and Docker-version Python bytecode."""
import ast
import base64
import dis
import gzip
import io
import json
import re
import sys
import tokenize
import types
from pathlib import Path

from control_flow import sources


def code_objects(co):
    yield co
    for inner in co.co_consts:
        if isinstance(inner,types.CodeType):
            yield from code_objects(inner)


def verify():
    page=Path(__file__).resolve().parents[2]/"docs/wiki/DOCUMENT_PROCESSING_SCENARIOS.html"
    data=json.loads(re.search(r'<script type="application/json" id="data">(.*?)</script>',page.read_text(encoding="utf-8"),re.DOTALL)[1])
    index=json.loads(gzip.decompress(base64.b64decode(data["controlFlow"])))
    assert not index["errors"], index["errors"]
    assert index["version"].split(".")[:2]==sys.version.split()[0].split(".")[:2]
    mods={m["path"]:m for m in index["modules"]}
    blobs=dict(sources(data["sha"]))
    assert mods.keys()==blobs.keys()
    bundled = Path(__file__).with_name("recordings") / f"examples-{data['sha']}.json.gz"
    if bundled.is_file():
        assert data["recordings"], "Bundled test traces missing from the generated atlas"
    if data["recordings"]:
        samples=json.loads(gzip.decompress(base64.b64decode(data["recordings"])))
        assert samples["sha"]==data["sha"]
        for file,name,line in samples["locations"]:
            mod=mods["OCR-document-parser/src/"+file]
            assert name and 1<=line<=len(mod["lines"]),(file,line)
        lim=len(samples["locations"])
        for test,sequence in samples["cases"].items():
            path=test.split("::")[0]
            assert path.startswith("tests/") and "OCR-document-parser/"+path in blobs,path
            assert sequence and min(sequence)>=0 and max(sequence)<lim
    jumps=handlers=linked=0
    for path,raw in blobs.items():
        module=mods[path]
        tree=ast.parse(raw,path)
        kinds=[tag for _,_,tag in module["sites"]]
        tokens=list(tokenize.tokenize(io.BytesIO(raw).readline))
        for word in ("else","elif","finally"):
            assert [(line,col) for line,col,tag in module["sites"] if tag==word]==[
                t.start for t in tokens if t.type==tokenize.NAME and t.string==word],(path,word)
        for cls in (ast.If,ast.For,ast.While,ast.Try,ast.AsyncFor,ast.ExceptHandler,ast.IfExp,
                    ast.Match,ast.With,ast.AsyncWith,ast.TryStar,ast.Break,ast.Continue,ast.Assert):
            assert kinds.count(cls.__name__)==sum(isinstance(n,cls) for n in ast.walk(tree)),(path,cls)
        for co,(name,line,blocks) in zip(code_objects(compile(raw,path,"exec",dont_inherit=True)),module["functions"],strict=True):
            assert (name,line)==(co.co_qualname,co.co_firstlineno)
            start={b[5]:i for i,b in enumerate(blocks)}
            instructions=list(dis.get_instructions(co))
            protected=dis.Bytecode(co).exception_entries
            bid=0
            for k,ins in enumerate(instructions):
                bid=start.get(ins.offset,bid)
                edges=blocks[bid][2]
                if ins.opcode in dis.hasjabs or ins.opcode in dis.hasjrel:
                    assert start[ins.argval] in [to for to,label in edges if label!="исключение"],(path,name,ins)
                    if ins.opname not in {"JUMP_BACKWARD","JUMP_BACKWARD_NO_INTERRUPT","JUMP_FORWARD","JUMP_ABSOLUTE"}:
                        assert start[instructions[k+1].offset] in [to for to,_ in edges]
                    jumps+=1
                handler=next((h for h in protected if h.start<=ins.offset<h.end),None)
                if handler:
                    assert [start[handler.target],"исключение"] in edges,(path,name,ins)
                    handlers+=1
            for block in blocks:
                assert all(-1<=target<len(blocks) for target,_ in block[2])
                if len(block)>6:
                    mid,fid=block[6]
                    assert index["modules"][mid]["functions"][fid][2]
                    assert block[1] in {"CALL","CALL_FUNCTION_EX"}
                    linked+=1
    print(json.dumps({"revision": data["sha"][:10],"files": len(mods),"jump_instructions": jumps,
                          "protected_instructions": handlers,"direct_call_sites": linked}))
    return 0


if __name__=="__main__":
    sys.exit(verify())
