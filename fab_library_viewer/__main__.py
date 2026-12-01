"""Commands for running and inspecting the local viewer."""

import argparse
import json
from pathlib import Path
import re
import sys

from . import operations as ops, server
from .storage import CatalogError, ensure_catalog, project_catalog, read_document, resolve_catalog


def load_checked(path):
    document = read_document(path)
    ensure_catalog(document)
    return project_catalog(document)


def mask_home_path(message):
    home = Path.home()
    if home.parent == home:
        return message
    separators = r"[\\/]+"
    pattern = separators.join(re.escape(part) for part in home.as_posix().split("/"))
    return re.sub(pattern + r"(?![\w.-])", "%USERPROFILE%" if sys.platform == "win32" else "~",
                  message, flags=re.IGNORECASE if sys.platform == "win32" else 0)


def terminal_message(error):
    detail = mask_home_path(str(error))
    for marker, korean in (
        ("Launcher database not found:", "런처 DB 또는 캐시 파일을 찾을 수 없습니다."),
        ("Catalog not found:", "카탈로그 파일을 찾을 수 없습니다."),
        ("Invalid library catalog:", "카탈로그 형식이 올바르지 않습니다."),
        ("must differ", "카탈로그 저장 경로는 런처 파일과 달라야 합니다."),
    ):
        if marker in detail:
            return f"{korean}\n상세 원인: {detail}"
    return detail


def search(args, path):
    assets = load_checked(path)["items"]
    for term in " ".join(args.query).casefold().split():
        assets = [asset for asset in assets if term in " ".join(
            [asset["title"], asset["publisher"], asset["category"], *asset["tags"]]
        ).casefold()]
    if args.category:
        assets = [asset for asset in assets if args.category.casefold() in asset["category"].casefold()]
    if args.engine:
        assets = [asset for asset in assets if args.engine in asset["engine_versions"]
                  or (args.include_unknown_engine and not asset["engine_versions"])]
    if args.downloaded:
        assets = [asset for asset in assets if asset["local_path"]]
    if args.listing_type:
        assets = [asset for asset in assets if asset["listing_type"].casefold() == args.listing_type.casefold()]
    for needle, fields in (
        (args.format, ("asset_formats",)), (args.tag, ("tags", "user_tags")),
        (args.collection, ("collections",)), (args.style, ("style_tags",)), (args.feature, ("feature_tags",)),
    ):
        if needle is not None:
            sought = needle.strip().casefold()
            assets = [asset for asset in assets if any(
                sought == value.casefold() for field in fields for value in asset[field]
            )]
    assets.sort(key=lambda item: (item["title"].casefold(), item["listing_id"]))
    selected = assets[:max(args.limit, 0)]
    if args.as_json:
        print(json.dumps(selected, indent=2, ensure_ascii=False))
    elif selected:
        for asset in selected:
            print(f"{asset['title']} — {asset['publisher']} ({asset['category']})")
    else:
        print("조건에 맞는 에셋이 없습니다.")


def enrich(args, path):
    if args.from_file or args.formats_file:
        if not args.from_file or not args.listing_id or args.all or args.limit is not None:
            raise CatalogError("--from-file에는 --listing-id가 필요합니다. --all과 --limit은 함께 쓸 수 없습니다.")
        data = []
        for filename in (args.from_file, args.formats_file):
            if filename is None:
                data.append("")
                continue
            with filename.expanduser().open("rb") as handle:
                content = handle.read(ops.MAX_PASTED_JSON_BYTES + 1)
            if len(content) > ops.MAX_PASTED_JSON_BYTES:
                raise CatalogError("붙여넣은 JSON이 크기 한도를 넘었습니다.")
            data.append(content.decode("utf-8-sig"))
        result = ops.enrich_manual(path, args.listing_id, *data)
        print(f"직접 가져오기 완료 {result['listing_id']}")
        return 0
    result = ops.enrich_catalog(path, listing_id=args.listing_id or "", all_items=args.all, limit=args.limit)
    print(f"{result['succeeded']}개 성공, {result['failed']}개 실패, {result['not_attempted']}개 미시도")
    for failure in result["errors"]:
        print(mask_home_path(f"보강 실패 {failure['listing_id']} ({failure['title']}) — {failure['reason']}"), file=sys.stderr)
    if result["stopped"]:
        print(mask_home_path(f"보강을 중단했습니다. 상세 원인: {result['stopped']}"), file=sys.stderr)
    print(f"보강 대기 {result['remaining']}개")
    return int(bool(result["failed"]))


def parser():
    root = argparse.ArgumentParser(prog="python -m fab_library_viewer", description="Fab 라이브러리 뷰어")
    root.add_argument("--catalog", type=Path, help="개인 카탈로그 경로")
    commands = root.add_subparsers(dest="command", required=True)
    viewer = commands.add_parser("view", help="브라우저에서 로컬 뷰어 열기")
    viewer.add_argument("--port", type=int, help="포트 번호 (0이면 운영체제가 빈 포트를 선택)")
    viewer.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않음")
    commands.add_parser("path", help="현재 카탈로그 파일 경로 보기")
    commands.add_parser("validate", help="카탈로그 검증")
    importer = commands.add_parser("import-launcher", help="런처 보유 정보 가져오기")
    importer.add_argument("--launcher-db", type=Path)
    importer.add_argument("--catalog-cache", type=Path)
    finder = commands.add_parser("search", help="저장한 에셋에서 찾기")
    finder.add_argument("query", nargs="*")
    for option in ("category", "engine", "format", "tag", "collection", "style", "feature"):
        finder.add_argument("--" + option)
    finder.add_argument("--downloaded", action="store_true")
    finder.add_argument("--include-unknown-engine", action="store_true")
    finder.add_argument("--type", dest="listing_type")
    finder.add_argument("--limit", type=int, default=10)
    finder.add_argument("--json", dest="as_json", action="store_true")
    metadata = commands.add_parser("enrich", help="개별 정보 보강 진단 또는 복사한 JSON에서 가져오기")
    metadata.add_argument("--listing-id")
    metadata.add_argument("--all", action="store_true")
    metadata.add_argument("--limit", type=int)
    metadata.add_argument("--from-file", type=Path)
    metadata.add_argument("--formats-file", type=Path)
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        location = resolve_catalog(args.catalog)
        if args.command == "view":
            args.catalog = location
            return server.cmd_view(args)
        if args.command == "path":
            print(location)
        elif args.command == "validate":
            print(mask_home_path(f"카탈로그 검증 완료 ({len(load_checked(location)['items'])}개) {location}"))
        elif args.command == "search":
            search(args, location)
        elif args.command == "enrich":
            return enrich(args, location)
        elif args.command == "import-launcher":
            db = (args.launcher_db or ops.DEFAULT_LAUNCHER_DB).expanduser().resolve()
            cache = (args.catalog_cache or ops.DEFAULT_CATALOG_CACHE).expanduser().resolve()
            with ops.installation_slot(wait=True):
                result = ops.import_launcher(location, db, cache)
            print(f"런처 가져오기 완료. {result['added']}개 추가, {result['updated']}개 갱신")
            if not db.is_file():
                print("런처 DB가 없어 보유 기록만 가져왔습니다.")
            if not cache.is_file():
                print("카탈로그 캐시가 없어 런처 DB만 가져왔습니다.")
        return 0
    except (CatalogError, OSError, ValueError) as error:
        print(f"오류: {terminal_message(error)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    for output in (sys.stdout, sys.stderr):
        output.reconfigure(encoding=None if output.isatty() else "utf-8", errors="backslashreplace")
    raise SystemExit(main())
