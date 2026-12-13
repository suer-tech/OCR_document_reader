"""Resolve direct project calls without importing project modules or running decorators."""
import ast
from collections import defaultdict


def module_name(path):
    if "/src/" in path:
        path=path.split("/src/",1)[1]
    elif path.startswith("OCR-document-parser/"):
        path=path.split("/",1)[1]
    return path.removesuffix(".py").replace("/",".").removesuffix(".__init__")


def dotted(expr):
    if isinstance(expr,ast.Name):
        return expr.id
    if isinstance(expr,ast.Attribute):
        base=dotted(expr.value)
        return base+"."+expr.attr if base else None
    return None


def link_calls(modules, deferred, callable_ids):
    symbols=defaultdict(list)
    for mid,m in enumerate(modules):
        base=module_name(m["path"])
        for fid, (name,_,_) in enumerate(m["functions"]):
            if (mid,fid) in callable_ids and "<" not in name.replace(".<locals>.",""):
                symbols[base+"."+name.replace(".<locals>.",".")].append([mid,fid])
    for mid,m in enumerate(modules):
        base=module_name(m["path"])
        tree=ast.parse("\n".join(m["lines"]))
        lookup={}
        class Namespace(ast.NodeVisitor):
            def __init__(self):
                self.scope=[]
                self.aliases=[{}]
                self.owner=None
            def named(self,n):
                old=self.owner
                if isinstance(n,ast.ClassDef):
                    self.owner=".".join([base,*self.scope,n.name])
                self.scope.append(n.name)
                self.aliases.append({})
                self.generic_visit(n)
                self.aliases.pop()
                self.scope.pop()
                self.owner = old

            visit_ClassDef=visit_FunctionDef=visit_AsyncFunctionDef=named
            def visit_Import(self,n):
                for a in n.names:
                    self.aliases[-1][a.asname or a.name.split(".")[0]]=a.name if a.asname else a.name.split(".")[0]
            def visit_ImportFrom(self,n):
                parts=base.split(".")[:-1] if not m["path"].endswith("__init__.py") else base.split(".")
                prefix=parts[:len(parts)-n.level+1] if n.level else []
                origin=".".join([*prefix,*([n.module] if n.module else [])])
                for a in n.names:
                    self.aliases[-1][a.asname or a.name]=origin+"."+a.name
            def visit_Call(self,n):
                name=dotted(n.func)
                if name:
                    head,_,tail=name.partition(".")
                    targets=[]
                    if head in {"self","cls"} and self.owner and tail:
                        targets.append(self.owner+"."+tail)
                    else:
                        for level in reversed(self.aliases):
                            if head in level:
                                targets.append(level[head]+("."+tail if tail else ""))
                                break
                        targets.extend(".".join([base,*self.scope[:i],name]) for i in range(len(self.scope),-1,-1))
                    for target in targets:
                        addresses=symbols.get(target) or symbols.get(target+".__init__")
                        if addresses and len(addresses)==1:
                            dest=addresses[0]
                            # Calling an async/generator function creates an object.
                            # Only expand async bodies here for an immediate await.
                            if tuple(dest) in deferred and id(n) not in awaited:
                                break
                            lookup[(n.lineno,n.col_offset,n.end_lineno,n.end_col_offset)]=dest
                            break
                self.generic_visit(n)
        awaited={id(n.value) for n in ast.walk(tree) if isinstance(n,ast.Await)}
        for n in ast.walk(tree):
            if isinstance(n,ast.Call) and dotted(n.func) in {"asyncio.run","asyncio.wait_for","asyncio.gather",
                                                            "asyncio.create_task","loop.create_task"}:
                awaited.update(id(a) for a in n.args)
        Namespace().visit(tree)
        for _,_,blocks in m["functions"]:
            for block in blocks:
                if len(block)>6:
                    target=lookup.get(tuple(block[6]))
                    if target is None:
                        del block[6:]
                    else:
                        block[6]=target
