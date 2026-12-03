"""Direct Python import edges from the exact OCR revision, including function-local imports."""
import ast
import io
import subprocess
import tarfile


def module_routes(root, sha, src):
    archive = subprocess.check_output(["git", "archive", sha, src], cwd=root,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        files = {f.name[len(src)+1:]: tar.extractfile(f).read() for f in tar
                 if f.isfile() and f.name.endswith(".py")}
    def module(path):
        return ("ocr_platform."+path[:-3].replace("/",".")).removesuffix(".__init__")
    by_name = {module(f): f for f in files}
    imports = {}
    for path, content in files.items():
        found = set()
        package = module(path).split(".")
        if not path.endswith("/__init__.py"):
            package = package[:-1]
        for n in ast.walk(ast.parse(content, filename=path)):
            if isinstance(n, ast.Import):
                found.update(a.name for a in n.names)
            elif isinstance(n, ast.ImportFrom):
                names = package[:len(package)-n.level+1] if n.level else []
                base = ".".join([*names, *([n.module] if n.module else [])])
                found.add(base)
                found.update(base+"."+a.name for a in n.names)
        imports[path] = sorted({by_name[x] for x in found if x in by_name} - {path})
    pending = ["api/main.py","workers/pipeline_worker.py"]
    visited = set()
    while pending:
        path = pending.pop()
        if path not in visited and path in imports:
            visited.add(path)
            pending.extend(imports[path])
    result = []
    for path in sorted(visited):
        def node(name, target=""):
            return {"label": name.split("/")[-1], "kind": "step", "files": [name], "missing": [], "target": target}
        nodes = {"src": node(path)}
        edges = []
        for i, other in enumerate(imports[path]):
            key = "m"+str(i)
            nodes[key] = node(other, "code:"+other)
            edges.append(["src",key,"flow",""])
        result.append({"id": "code:"+path, "title": path, "nodes": nodes, "edges": edges, "ranks": []})
    return result
