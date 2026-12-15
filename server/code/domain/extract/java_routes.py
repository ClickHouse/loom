"""Spring MVC and WebFlux, JAX-RS and Micronaut annotation routes in Java as `http_route`
facets, read only where the reading is unambiguous.

- **Gates.** A file whose tree has a syntax error gives no route: each skip below proves that
  something is absent from the tree (a `superclass`, an annotation, a field of a name), and
  error recovery can leave a declaration's or an annotation's tokens in an ERROR node, or in
  a sibling before the class they belong to, where no check sees them. Otherwise a
  framework is read only in a file whose source names one of its packages, and an
  annotation counts for it when the file imports the package (single-type, on-demand or
  static) or the annotation is written with the package.
- **Classes.** Only a concrete, non-generic class is read: no interface, enum, record,
  annotation type, `abstract` or generic class, and nothing inside an interface. Interfaces
  also declare clients (Feign, MicroProfile REST Client) and generated API contracts. A
  member class is read on its own, and only when `static`: an inner or local class is never
  a bean, and an enclosing class's prefix never applies.
- **Spring.** A class needs `@RestController` or `@Controller`; one with `@RepositoryRestController`
  or `@BasePathAwareController` is skipped (its paths sit under a configured base path). The
  class's `@RequestMapping` `value` or `path` (aliases, an array gives several) prefixes each
  method's `@GetMapping` … `@PatchMapping` or `@RequestMapping`, whose `method=` the class's
  own unions with; no verb at all is `ANY`. A class with no `@RequestMapping` of its own is
  skipped when it extends a class, implements an interface, or carries an annotation outside
  `_SPRING_PLAIN_CLASS_ANNOTATIONS`: a superclass, an interface or a composed annotation can
  give it a prefix that is not read.
- **JAX-RS.** A class's `@Path` prefixes each method's `@Path` (none: the class's alone)
  under each of the method's `@GET` … `@OPTIONS`. A method with `@Path` and no verb is a
  sub-resource locator, whose routes depend on its caller: none.
- **Micronaut.** A `@Controller` class's value (else `/`) prefixes each `@Get` … `@Options`
  method's `value`, `uri` or `uris` (else `/`), its query and fragment expansions dropped.

A value that is not read (`java_annotations.strings`) or holds `${` (configuration) skips its
route, and an unread class prefix skips the class. Whitespace is dropped from a path, and the
facet sits on the method's mapping annotation, inside the method's span. A file keeps its
first `lane_tree.MAX_ROUTE_FACETS` routes. Pure over the parse.
"""

from __future__ import annotations

import re
from typing import Any

from server.code.domain.extract.java_annotations import (
    Annotation,
    TypeScope,
    annotations_of,
    body_members,
    imports_any,
    modifier_keywords,
    names,
    strings,
    type_scope,
)
from server.code.domain.extract.lane_tree import RouteFacets, route_join
from server.code.domain.extract.lang_java import java_imports
from server.code.domain.extract.lang_sql_model import Facet
from server.code.domain.extract.treesitter import ParsedFile

SPRING_WEB: tuple[str, ...] = ("org.springframework.web.bind.annotation",)
JAX_RS: tuple[str, ...] = ("javax.ws.rs", "jakarta.ws.rs")
MICRONAUT: tuple[str, ...] = ("io.micronaut.http.annotation",)
_FRAMEWORKS = (SPRING_WEB, JAX_RS, MICRONAUT)

_SPRING_VERBS = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "DeleteMapping": "DELETE",
    "PatchMapping": "PATCH",
}
_SPRING_STEREOTYPES = frozenset({"RestController", "Controller"})
# The class annotations that never carry a request mapping. A Spring class is read only
# when it has a stereotype; one with no `@RequestMapping` of its own, only when every
# annotation on it is here: a composed annotation meta-annotated with `@RequestMapping`
# gives the class a prefix this reader cannot see.
_SPRING_PLAIN_CLASS_ANNOTATIONS = frozenset(
    {
        "RestController",
        "Controller",
        "ResponseBody",
        "CrossOrigin",
        "Validated",
        "ResponseStatus",
        "SessionAttributes",
        "Transactional",
        "PreAuthorize",
        "PostAuthorize",
        "Secured",
        "RolesAllowed",
        "PermitAll",
        "DenyAll",
        "Profile",
        "Lazy",
        "Scope",
        "Primary",
        "Order",
        "Timed",
        "Observed",
        "Tag",
        "Tags",
        "Api",
        "Hidden",
        "SecurityRequirement",
        "SecurityRequirements",
        "Slf4j",
        "Log4j2",
        "Log",
        "CommonsLog",
        "RequiredArgsConstructor",
        "AllArgsConstructor",
        "NoArgsConstructor",
        "Getter",
        "Setter",
        "Deprecated",
        "SuppressWarnings",
    }
)
# Spring Data REST controllers: their paths sit under a base path set in configuration
_SPRING_DATA_REST = frozenset({"RepositoryRestController", "BasePathAwareController"})
# The verbs a route facet names besides `ANY`, which are also JAX-RS's verb annotations. A
# Spring `method=` that names another (`TRACE`) or is not read gives its mapping up rather
# than a route under a verb it does not serve.
_HTTP_VERBS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})
_MICRONAUT_VERBS = {
    "Get": "GET",
    "Post": "POST",
    "Put": "PUT",
    "Delete": "DELETE",
    "Patch": "PATCH",
    "Head": "HEAD",
    "Options": "OPTIONS",
}
_RFC6570_DROP = re.compile(r"\{[?&#][^{}]*\}")  # Micronaut query and fragment expansions
# A framework's class annotation: the elements its prefix is read from, and the prefixes it
# has without them (JAX-RS's `@Path` requires a value)
_PREFIXES: dict[tuple[str, ...], tuple[tuple[str, ...], list[str | None]]] = {
    SPRING_WEB: (("value", "path"), [""]),
    JAX_RS: (("value",), []),
    MICRONAUT: (("value",), ["/"]),
}
# The types whose bodies are walked; nothing inside an interface or an annotation type is
# read
_CLASS_LIKE = frozenset({"class_declaration", "enum_declaration", "record_declaration"})


class _Controller:
    """A class whose methods one framework reads: its route-prefix annotation (None for a
    Spring class without one), the class's scope, and its prefixes, read once."""

    def __init__(
        self, framework: tuple[str, ...], mapping: Annotation | None, scope: TypeScope
    ) -> None:
        self.framework = framework
        self.mapping = mapping
        self.scope = scope
        self._prefixes: list[str] | None = None

    def prefixes(self, source: bytes) -> list[str]:
        """The class's prefixes as written, tidied; none when one is not read."""
        if self._prefixes is None:
            keys, default = _PREFIXES[self.framework]
            found = (
                _element_strings(self.mapping, keys, source, self.scope, header=True)
                if self.mapping is not None
                else []
            ) or default
            self._prefixes = [] if None in found else _tidy(found, self.framework)
        return self._prefixes

    def verbs(self, source: bytes) -> list[str]:
        """The `method=` verbs of a Spring class's `@RequestMapping`, which its methods'
        mappings union with."""
        if self.mapping is None or "method" not in self.mapping.elements:
            return []
        return names(self.mapping.elements["method"], source)


class _JavaRoutes:
    def __init__(self, source: bytes, imported: dict[tuple[str, ...], bool]) -> None:
        self.source = source
        # each framework whose package the file names → whether the file imports it
        self.imported = imported
        self.out = RouteFacets()

    def run(self, root: Any) -> list[Facet]:
        # (a declaration, the scope of the type around it, the controllers of the class
        # whose body holds it)
        stack: list[tuple[Any, TypeScope | None, list[_Controller]]] = [
            (kid, None, []) for kid in reversed(root.named_children)
        ]
        while stack and not self.out.full:
            node, outer, controllers = stack.pop()
            if node.type == "method_declaration":
                for controller in controllers:
                    self._method(node, controller)
                continue
            if node.type not in _CLASS_LIKE:
                continue
            if (
                outer is not None
                and node.type == "class_declaration"
                and "static" not in modifier_keywords(node)
            ):
                continue  # an inner class, never a bean of its own
            scope = type_scope(node, self.source, outer)
            read = self._controllers(node, scope) if node.type == "class_declaration" else []
            stack.extend((kid, scope, read) for kid in reversed(body_members(node)))
        return self.out.facets

    def _counts(self, annotation: Annotation, framework: tuple[str, ...]) -> bool:
        """Whether an annotation is the framework's: imported, or written with its package."""
        if annotation.written == annotation.name:
            return self.imported[framework]
        return annotation.written.startswith(tuple(p + "." for p in framework))

    def _own(
        self, anns: list[Annotation], name: str, framework: tuple[str, ...]
    ) -> Annotation | None:
        return next((a for a in anns if a.name == name and self._counts(a, framework)), None)

    def _controllers(self, decl: Any, scope: TypeScope) -> list[_Controller]:
        """The frameworks that read the class's methods: a concrete, non-generic class that
        carries each one's class annotation."""
        if "abstract" in modifier_keywords(decl) or decl.child_by_field_name("type_parameters"):
            return []
        anns = annotations_of(decl, self.source)
        out: list[_Controller] = []
        if SPRING_WEB in self.imported:
            simple = {a.name for a in anns}
            own = self._own(anns, "RequestMapping", SPRING_WEB)
            if (
                simple & _SPRING_STEREOTYPES
                and not simple & _SPRING_DATA_REST
                and (
                    own is not None
                    or not (scope.inherits or simple - _SPRING_PLAIN_CLASS_ANNOTATIONS)
                )
            ):
                out.append(_Controller(SPRING_WEB, own, scope))
        for framework, name in ((JAX_RS, "Path"), (MICRONAUT, "Controller")):
            if framework in self.imported and (own := self._own(anns, name, framework)):
                out.append(_Controller(framework, own, scope))
        return out

    def _method(self, decl: Any, controller: _Controller) -> None:
        framework, source = controller.framework, self.source
        anns = [a for a in annotations_of(decl, source) if self._counts(a, framework)]
        if framework is SPRING_WEB:
            for a in anns:
                if a.name in _SPRING_VERBS:
                    verbs = [_SPRING_VERBS[a.name]]
                elif a.name == "RequestMapping":
                    verbs = names(a.elements["method"], source) if "method" in a.elements else []
                else:
                    continue
                verbs = list(dict.fromkeys([*verbs, *controller.verbs(source)]))
                if _HTTP_VERBS.issuperset(verbs):
                    paths = _element_strings(a, ("value", "path"), source, controller.scope) or [""]
                    self._add(verbs or ["ANY"], controller, paths, a.line)
        elif framework is JAX_RS:
            path = next((a for a in anns if a.name == "Path"), None)
            paths = (
                [""]
                if path is None
                else _element_strings(path, ("value",), source, controller.scope)
            )
            for a in anns:
                if a.name in _HTTP_VERBS:
                    self._add([a.name], controller, paths, a.line)
        else:
            for a in anns:
                if a.name in _MICRONAUT_VERBS:
                    paths = _element_strings(
                        a, ("value", "uri", "uris"), source, controller.scope
                    ) or ["/"]
                    self._add([_MICRONAUT_VERBS[a.name]], controller, paths, a.line)

    def _add(
        self, verbs: list[str], controller: _Controller, paths: list[str | None], line: int
    ) -> None:
        """One route per verb × class prefix × method path, a path not read skipped."""
        prefixes = controller.prefixes(self.source)
        kept = _tidy(paths, controller.framework)
        for verb in self.out.each(verbs):
            for prefix in self.out.each(prefixes):
                for path in self.out.each(kept):
                    self.out.add(verb, route_join(prefix, path), line, 1.0)


def _element_strings(
    annotation: Annotation,
    keys: tuple[str, ...],
    source: bytes,
    scope: TypeScope,
    *,
    header: bool = False,
) -> list[str | None]:
    """The strings of an annotation's elements named `keys`, in that order; [] when it has
    none of them."""
    return [
        s
        for key in keys
        if key in annotation.elements
        for s in strings(annotation.elements[key], source, scope, header=header)
    ]


def _tidy(paths: list[str | None], framework: tuple[str, ...]) -> list[str]:
    """The paths that are read and hold no `${…}` placeholder, whitespace dropped; Micronaut's
    with their query and fragment expansions dropped, `{/x}` written `/{x}` and `{+x}`
    written `{x}`."""
    out: list[str] = []
    for path in paths:
        if path is None or "${" in path:
            continue
        path = "".join(path.split())
        if framework is MICRONAUT:
            path = _RFC6570_DROP.sub("", path).replace("{/", "/{").replace("{+", "{")
        out.append(path)
    return out


def route_facets(pf: ParsedFile) -> list[Facet]:
    """The `http_route` facets of one Java file (`RouteFacets`): the annotation routes in
    source order. A file whose tree has an error gives none: a recovered tree cannot show
    that a clause or an annotation is absent."""
    if pf.tree is None or pf.tree.root_node.has_error:
        return []
    named = [f for f in _FRAMEWORKS if any(p.encode() in pf.source for p in f)]
    if not named:
        return []
    imports = java_imports(pf)
    imported = {f: imports_any(imports, f) for f in named}
    return _JavaRoutes(pf.source, imported).run(pf.tree.root_node)


def may_have_routes(pf: ParsedFile) -> bool:
    """Whether this reader decides the file's routes: its tree has an error, or its source
    names a package of `SPRING_WEB`, `JAX_RS` or `MICRONAUT`. Such a file rides the facet
    stage, so a re-read that gives no route tombstones the routes of its last read."""
    if pf.tree is not None and pf.tree.root_node.has_error:
        return True
    return any(p.encode() in pf.source for f in _FRAMEWORKS for p in f)


__all__ = ["JAX_RS", "MICRONAUT", "SPRING_WEB", "may_have_routes", "route_facets"]
