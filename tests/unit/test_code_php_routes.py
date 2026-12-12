"""Laravel and Symfony routes as `http_route` facets (`php_routes`): Laravel's registrations
under their group prefixes and `routes/api.php`'s `/api`, resource expansions, and Symfony's
route attributes and annotations under their class prefix."""

from __future__ import annotations

import pytest

pytest.importorskip("tree_sitter_php")

from server.code.app.index.ingest_chunks import _chunks_for
from server.code.app.index.ingest_parse import _facets_ride_symbols, parse_for_ingest
from server.code.domain.extract.lang_php import parse_php
from server.code.domain.extract.php_routes import route_facets


def _routes(path: str, src: bytes) -> list[tuple[str, int, float]]:
    return [(f.name, f.line, f.confidence) for f in route_facets(parse_php(path, src))]


def test_route_get_names_its_method_and_path() -> None:
    src = b"<?php\nRoute::get('/users/{id}', [UserController::class, 'show']);\n"
    (facet,) = route_facets(parse_php("routes/web.php", src))
    assert (facet.kind, facet.name, facet.ordinal, facet.line, facet.confidence) == (
        "http_route",
        "GET /users/{id}",
        1,
        2,
        1.0,
    )


def test_routes_api_php_is_under_api() -> None:
    src = b"<?php\nRoute::get('users/{id?}', [UserController::class, 'show']);\n"
    assert _routes("routes/api.php", src) == [("GET /api/users/{id}", 2, 1.0)]
    assert _routes("app/routes/api.php", src) == [("GET /api/users/{id}", 2, 1.0)]
    assert _routes("routes/myapi.php", src) == [("GET /users/{id}", 2, 1.0)]


def test_prefix_group_nests() -> None:
    src = b"""<?php
Route::prefix('v1')->middleware('auth')->group(function () {
    Route::get('/orders', [OrderController::class, 'index']);
    Route::prefix('admin')->group(fn () => Route::post('reports', ReportController::class));
});
Route::get('/after', AfterController::class);
Route::controller(OrderController::class)->group(function () {
    Route::get('/orders/{id}', 'show');
});
"""
    assert _routes("routes/web.php", src) == [
        ("GET /v1/orders", 3, 1.0),
        ("POST /v1/admin/reports", 4, 1.0),
        ("GET /after", 6, 1.0),
        ("GET /orders/{id}", 8, 1.0),  # a controller group adds no prefix
    ]


def test_group_with_a_prefix_array() -> None:
    src = b"""<?php
Route::group(['prefix' => 'admin', 'middleware' => 'auth'], function () {
    Route::get('/users', [AdminController::class, 'users']);
});
"""
    assert _routes("routes/web.php", src) == [("GET /admin/users", 3, 1.0)]


def test_match_gives_each_listed_verb() -> None:
    src = b"<?php\nRoute::match(['get', 'post'], '/x', fn () => 1);\n"
    assert _routes("routes/web.php", src) == [("GET /x", 2, 1.0), ("POST /x", 2, 1.0)]


def test_any_and_view() -> None:
    src = (
        b"<?php\nRoute::any('/hook', HookController::class);\nRoute::view('/welcome', 'welcome');\n"
    )
    assert _routes("routes/web.php", src) == [("ANY /hook", 2, 1.0), ("GET /welcome", 3, 1.0)]


def test_resource_expands_to_seven_routes() -> None:
    src = b"<?php\nRoute::resource('photos', PhotoController::class);\n"
    assert _routes("routes/web.php", src) == [
        ("GET /photos", 2, 0.9),
        ("GET /photos/create", 2, 0.9),
        ("POST /photos", 2, 0.9),
        ("GET /photos/{id}", 2, 0.9),
        ("GET /photos/{id}/edit", 2, 0.9),
        ("PUT /photos/{id}", 2, 0.9),
        ("DELETE /photos/{id}", 2, 0.9),
    ]


def test_api_resource_expands_to_five() -> None:
    src = b"<?php\nRoute::apiResource('photos.comments', CommentController::class);\n"
    assert _routes("routes/web.php", src) == [
        ("GET /photos/{id}/comments", 2, 0.9),
        ("POST /photos/{id}/comments", 2, 0.9),
        ("GET /photos/{id}/comments/{id}", 2, 0.9),
        ("PUT /photos/{id}/comments/{id}", 2, 0.9),
        ("DELETE /photos/{id}/comments/{id}", 2, 0.9),
    ]


def test_router_variable_lumen() -> None:
    src = b"""<?php
$router->get('/lumen/{id}', 'UserController@show');
$router->group(['prefix' => 'api'], function () use ($router) {
    $router->post("/users", 'UserController@store');
});
$cache->get('key');
"""
    assert _routes("routes/web.php", src) == [
        ("GET /lumen/{id}", 2, 1.0),
        ("POST /api/users", 4, 1.0),
    ]


def test_symfony_class_and_method_attributes() -> None:
    src = b"""<?php
namespace App\\Controller;

use Symfony\\Component\\Routing\\Attribute\\Route;

#[Route('/orders', name: 'orders_')]
class OrderController extends AbstractController
{
    #[Route('/{id<\\d+>}', methods: ['GET'])]
    public function show(int $id): Response {}

    #[\\Symfony\\Component\\Routing\\Attribute\\Route(path: '/new', methods: 'POST')]
    public function create(): Response {}

    #[Route('')]
    public function index(): Response {}
}
"""
    pf = parse_php("src/Controller/OrderController.php", src)
    assert _routes(pf.path, src) == [
        ("GET /orders/{id}", 9, 1.0),
        ("POST /orders/new", 12, 1.0),
        ("ANY /orders", 15, 1.0),
    ]
    (show,) = [s for s in pf.symbols if s.name == "show"]
    assert show.start_line == 9  # the attribute's line is inside the method's span


def test_symfony_annotation_at_point_nine() -> None:
    src = b"""<?php
/**
 * @Route("/blog")
 */
class BlogController
{
    /**
     * Shows one post.
     *
     * @Route("/{slug}", name="post", methods={"GET","HEAD"})
     */
    public function post(string $slug) {}

    // @Route("/not-a-doc-comment")
    public function draft() {}
}
"""
    # on the method's first line, inside its span; a plain comment is no annotation
    assert _routes("src/Controller/BlogController.php", src) == [
        ("GET /blog/{slug}", 12, 0.9),
        ("HEAD /blog/{slug}", 12, 0.9),
    ]


def test_a_path_that_is_not_a_literal_is_skipped() -> None:
    src = b"""<?php
Route::get($path, Handler::class);
Route::get("/users/{$id}", Handler::class);
Route::prefix($version)->group(function () {
    Route::get('/hidden', Handler::class);
});
Route::get();
#[Route(Routes::BASE)]
class ItemController
{
    #[Route('/x', methods: [Request::METHOD_GET])]
    public function x() {}
    #[Route('/y')]
    public function y() {}
}
Route::post('/shown', Handler::class);
"""
    # a class prefix that is not a literal hides its methods' routes
    assert _routes("routes/web.php", src) == [("POST /shown", 16, 1.0)]


def test_truncated_routes_file_does_not_raise() -> None:
    src = b"""<?php
Route::prefix('v1')->group(function () {
    Route::get('/orders', [OrderController::class, 'index']);
    Route::apiResource('carts', CartController::class);
});
#[Route('/orders')]
class OrderController { #[Route('/{id}', methods: ['GET'])] public function show() {} }
"""
    for end in range(len(src) + 1):
        route_facets(parse_php("routes/api.php", src[:end]))


def test_facets_ride_symbols_for_a_route_file() -> None:
    src = b"<?php\nRoute::get('/orders/{id}', [OrderController::class, 'show']);\n"
    pf, err = parse_for_ingest("routes/api.php", src)
    assert pf is not None and not err and pf.lang == "php"
    _chunks, _prefixes, got = _chunks_for(pf, pf.path, pf.source, 6000)
    assert [(f.kind, f.name, f.line) for f in got] == [("http_route", "GET /api/orders/{id}", 2)]
    assert _facets_ride_symbols(pf, pf.path, False, got)
