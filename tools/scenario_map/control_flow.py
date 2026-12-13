"""Compile immutable Git blobs with the OCR Docker Python. Never import project code."""
import ast
import base64
import dis
import gzip
import io
import inspect
import json
from pathlib import Path
import re
import subprocess
import sys
import types
import tokenize


def sources(revision):
    tree = subprocess.check_output(["git", "ls-tree", "-r", "-z", revision])
    entries = []
    for row in tree.split(b"\0"):
        if not row:
            continue
        meta, path = row.split(b"\t", 1)
        if path.endswith(b".py"):
            entries.append((path.decode(), meta.split()[-1]))
    proc = subprocess.run(["git", "cat-file", "--batch"], check=True,
                          input=b"\n".join(sha for _, sha in entries)+b"\n", stdout=subprocess.PIPE)
    stream = io.BytesIO(proc.stdout)
    for path, digest in entries:
        sha, kind, size = stream.readline().split()
        assert sha == digest and kind == b"blob"
        raw = stream.read(int(size))
        assert stream.read(1) == b"\n"
        # Older revisions include literal credentials. Never embed them in the offline viewer.
        if path == "OCR-document-parser/verify_traces.py":
            raw = re.sub(rb"(?m)^(?:auth|url) *=.*$", b"# legacy connection settings omitted", raw)
        raw = re.sub(rb"(?:sk|pk)-lf-[a-zA-Z0-9_-]{20,}", b"[redacted]", raw)
        yield path, raw


# Each entry points at the exact source token/condition. The executable graph is
# kept separately so else/finally never become fictitious boolean decisions.
def sites(tree,source):
    for n in ast.walk(tree):
        kind = type(n).__name__
        parts = []
        if isinstance(n, (ast.If, ast.IfExp, ast.While, ast.Assert)):
            parts.append((kind, n.test))
        elif isinstance(n, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.Try, ast.TryStar,
                            ast.ExceptHandler, ast.Match, ast.Return, ast.Raise, ast.Break,
                            ast.Continue, ast.Yield, ast.YieldFrom, ast.Await)):
            parts.append((kind, n))
        elif isinstance(n, ast.BoolOp):
            parts.extend((type(n.op).__name__, v) for v in n.values[:-1])
        elif isinstance(n, ast.Compare) and len(n.ops)>1:
            parts.extend(("Compare", v) for v in n.comparators[:-1])
        elif isinstance(n, ast.comprehension):
            parts.append(("async for … in" if n.is_async else "for … in", n.iter))
            parts.extend(("if (comprehension)", cond) for cond in n.ifs)
        elif isinstance(n, ast.match_case):
            parts.append(("case", n.pattern))
            if n.guard:
                parts.append(("case if", n.guard))
        for tag, item in parts:
            yield [item.lineno, item.col_offset, tag]
    # These clause headers have no separate AST node. Token positions also
    # cover a ternary else and a loop's else without pointing at its body.
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type==tokenize.NAME and token.string in {"else","elif","finally"}:
            yield [*token.start,token.string]


def blocks(code):
    ins = list(dis.get_instructions(code))
    pos = {i.offset: k for k,i in enumerate(ins)}
    handlers = dis.Bytecode(code).exception_entries
    jumps = set(dis.hasjrel) | set(dis.hasjabs)
    terminals = {"RETURN_VALUE","RETURN_CONST","RAISE_VARARGS","RERAISE"}
    starts = {0}
    for k,i in enumerate(ins):
        if i.opcode in jumps:
            starts.add(pos[i.argval])
        if i.opcode in jumps or i.opname in terminals or i.opname in {"CALL","CALL_FUNCTION_EX"}:
            if k+1<len(ins):
                starts.add(k+1)
    for h in handlers:
        starts.add(pos[h.target])
        for offset in (h.start,h.end):
            # end may be one past the bytecode, or point to a hidden CACHE.
            k = next((k for k,i in enumerate(ins) if i.offset>=offset),len(ins))
            if k<len(ins):
                starts.add(k)
    starts = sorted(starts)
    block_at = {ins[k].offset:b for b,k in enumerate(starts)}
    out = []
    for b,left in enumerate(starts):
        right = starts[b+1] if b+1<len(starts) else len(ins)
        seq = ins[left:right]
        last = seq[-1]
        op = last.opname
        line = last.positions.lineno or next((i.positions.lineno for i in reversed(seq) if i.positions.lineno), code.co_firstlineno)
        edges = []
        if last.opcode in jumps:
            jump = block_at[last.argval]
            if op in {"JUMP_BACKWARD","JUMP_BACKWARD_NO_INTERRUPT","JUMP_FORWARD","JUMP_ABSOLUTE"}:
                edges.append([jump, "повтор" if jump<=b else "далее"])
            else:
                if "IF_FALSE" in op:
                    fall, taken = "истина", "ложь"
                elif "IF_TRUE" in op:
                    fall, taken = "ложь", "истина"
                elif "IF_NOT_NONE" in op:
                    fall, taken = "None", "значение"
                elif "IF_NONE" in op:
                    fall, taken = "значение", "None"
                elif op == "FOR_ITER":
                    fall, taken = "следующий элемент", "конец итерации"
                elif op == "SEND":
                    fall, taken = "приостановить", "готово"
                else:
                    fall, taken = "продолжить", "переход"
                edges.extend([[b+1,fall],[jump,taken]])
        elif op not in terminals and b+1<len(starts):
            edges.append([b+1,"далее"])
        for h in handlers:
            if h.start <= seq[0].offset < h.end:
                edges.append([block_at[h.target],"исключение"])
                break
        # A normal return remains a selectable exit even in a protected range.
        if op.startswith("RETURN") or (op in {"RAISE_VARARGS","RERAISE"} and not edges):
            edges.append([-1, "возврат" if op.startswith("RETURN") else "исключение наружу"])
        # An operation such as subscription, unpacking or a descriptor lookup
        # may itself raise, even with no explicit raise/except in this function.
        inert = {"CACHE","RESUME","NOP","PUSH_NULL","POP_TOP","LOAD_CONST","STORE_FAST",
                 "SWAP","COPY","RETURN_VALUE","RETURN_GENERATOR","EXTENDED_ARG",
                 "PRECALL","KW_NAMES","COPY_FREE_VARS","JUMP_FORWARD","JUMP_BACKWARD",
                 "JUMP_BACKWARD_NO_INTERRUPT"}
        if (op not in {"RAISE_VARARGS","RERAISE"} and any(i.opname not in inert for i in seq)
                and not any(e[1]=="исключение" for e in edges)):
            edges.append([-1,"исключение из блока"])
        first = next((i.positions.lineno for i in seq if i.positions.lineno),line)
        positions = [i.positions.lineno for i in seq if i.positions.lineno]
        out.append([line, op, edges, min(positions,default=first),max(positions,default=line), seq[0].offset])
        if op in {"CALL","CALL_FUNCTION_EX"}:
            p=last.positions
            out[-1].append([p.lineno,p.col_offset,p.end_lineno,p.end_col_offset])
    return out


def functions(code):
    yield code
    for const in code.co_consts:
        if isinstance(const,types.CodeType):
            yield from functions(const)


def catalogue(revision):
    modules = []
    errors = []
    deferred=set()
    callable_ids=set()
    for path, raw in sources(revision):
        source = raw.decode(tokenize.detect_encoding(io.BytesIO(raw).readline)[0])
        try:
            tree = ast.parse(source, filename=path)
            compiled = compile(tree,path,"exec",dont_inherit=True,optimize=0)
        except (ValueError,SyntaxError) as error:
            errors.append([path,str(error)])
            continue
        funcs=[]
        for fid,co in enumerate(functions(compiled)):
            address=(len(modules),fid)
            if co.co_flags & (inspect.CO_GENERATOR|inspect.CO_COROUTINE|inspect.CO_ASYNC_GENERATOR):
                deferred.add(address)
            if co.co_flags & inspect.CO_NEWLOCALS:
                callable_ids.add(address)
            funcs.append([co.co_qualname,co.co_firstlineno,blocks(co)])
        modules.append(dict(path=path, lines=source.replace("\r\n","\n").replace("\r","\n").split("\n"),
                            sites=sorted(sites(tree,source)),functions=funcs))
    from call_targets import link_calls
    link_calls(modules,deferred,callable_ids)
    return dict(modules=modules,errors=errors,version=sys.version.split()[0])


def packed_catalogue(revision):
    docker = subprocess.check_output(["git","show",revision+":OCR-document-parser/Dockerfile"]).decode()
    version = re.search(r"^FROM python:(\d+\.\d+)",docker,re.M).group(1)
    if version == f"{sys.version_info.major}.{sys.version_info.minor}":
        raw = json.dumps(catalogue(revision),ensure_ascii=False,separators=(",",":")).encode()
    else:
        import os
        python = ["py","-"+version] if os.name=="nt" else ["python"+version]
        raw = subprocess.check_output([*python, str(Path(__file__).resolve()), revision])
    obj = json.loads(raw)
    summary = [[m["path"],len(m["sites"]),len(m["functions"])] for m in obj["modules"]]
    return base64.b64encode(gzip.compress(raw,mtime=0)).decode(), summary, obj["errors"]


if __name__=="__main__":
    sys.stdout.buffer.write(json.dumps(catalogue(sys.argv[1]),ensure_ascii=False,separators=(",",":")).encode())
