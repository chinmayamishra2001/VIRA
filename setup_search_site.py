import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
API = "2025-05-01-preview"
REQUIRED_PERMISSIONS = {"userIds", "groupIds"}
TEMPLATE_DATASOURCE = "sharepoint-pmo-datasource"
TEMPLATE_INDEXER = "sharepoint-pmo-v2-indexer"
DOCUMENT_TYPES = ".pdf,.docx,.doc,.docm,.pptx,.ppt,.xlsx,.xls,.xlsm,.csv,.txt,.rtf,.md,.msg,.eml"
SKIP_LIBRARY = re.compile(r"photo|video|image|picture|media|site ?pages|site ?assets|style ?library|form ?templates|"
                          r"preservation|teams wiki|^pages$", re.I)


def http(method, url, headers, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={**headers, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            text = r.read()
            return r.status, json.loads(text) if text else {}
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode("utf-8", "replace")[:500]}


def graph_token():
    tenant, app_id, secret = (os.environ[k] for k in ("MICROSOFT_APP_TENANT_ID", "MICROSOFT_APP_ID", "MICROSOFT_APP_PASSWORD"))
    body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": app_id, "client_secret": secret,
                                   "scope": "https://graph.microsoft.com/.default"}).encode()
    with urllib.request.urlopen(f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", body, timeout=30) as r:
        return json.load(r)["access_token"]


def main():
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python setup_search_site.py <SharePoint site URL> [--apply] [--all-types]\n"
                         "Without --apply it only shows the plan. Only documents are indexed unless --all-types is given.")
    site_url = sys.argv[1].split("/Forms/")[0].rstrip("/")
    m = re.match(r"https://([^/]+)/sites/([^/]+)", site_url)
    if not m:
        raise SystemExit("Give the site address, e.g. https://bqubeglobal.sharepoint.com/sites/drilling")
    host, site_name = m.group(1), m.group(2)
    site_url = f"https://{host}/sites/{site_name}"
    prefix = "sharepoint-" + re.sub(r"[^a-z0-9]+", "-", site_name.lower()).strip("-")
    apply = "--apply" in sys.argv

    g = {"Authorization": "Bearer " + graph_token()}
    status, site = http("GET", f"https://graph.microsoft.com/v1.0/sites/{host}:/sites/{site_name}?$select=id,displayName", g)
    if status != 200:
        raise SystemExit(f"VIRA's app cannot open {site_url} (HTTP {status}). An admin must give the app read access to this site.")
    status, drives = http("GET", f"https://graph.microsoft.com/v1.0/sites/{site['id']}/drives?$select=name,webUrl,driveType", g)
    libraries = [d for d in drives.get("value", []) if d.get("driveType") == "documentLibrary"]
    keep = [d for d in libraries if not SKIP_LIBRARY.search(d["name"])]
    print(f"Site: {site['displayName']} ({site_url})")
    print(f"Libraries to index ({len(keep)} of {len(libraries)}):")
    for d in keep:
        print("   +", d["name"])
    for d in libraries:
        if d not in keep:
            print("   - skipped:", d["name"])

    s = {"api-key": os.environ["AZURE_SEARCH_API_KEY"]}
    ep = os.environ["AZURE_SEARCH_SERVICE_ENDPOINT"].rstrip("/")
    status, template_ds = http("GET", f"{ep}/datasources/{TEMPLATE_DATASOURCE}?api-version={API}", s)
    status_i, template_ix = http("GET", f"{ep}/indexers/{TEMPLATE_INDEXER}?api-version={API}", s)
    if status != 200 or status_i != 200:
        raise SystemExit("Could not read the PMO data source / indexer to copy (is AZURE_SEARCH_API_KEY an admin key?)")
    if not REQUIRED_PERMISSIONS <= set(template_ds.get("indexerPermissionOptions") or []):
        raise SystemExit(f"Stopped: the PMO data source's permission settings could not be read "
                         f"(got {template_ds.get('indexerPermissionOptions')}), so per-user access could not be guaranteed.")
    query = ";".join("includeLibrary=" + urllib.parse.quote(d["webUrl"], safe=":/%") for d in keep)
    datasource = {k: v for k, v in template_ds.items() if not k.startswith("@") and k not in ("name", "credentials", "container", "description")}
    datasource.update({
        "name": f"{prefix}-datasource",
        "description": f"VIRA knowledge search: {site['displayName']}",
        "credentials": {"connectionString": f"SharePointOnlineEndpoint={site_url};ApplicationId={os.environ['MICROSOFT_APP_ID']};"
                                            f"ApplicationSecret={os.environ['MICROSOFT_APP_PASSWORD']};TenantId={os.environ['MICROSOFT_APP_TENANT_ID']}"},
        "container": {"name": "useQuery", "query": query},
    })
    indexer = {k: v for k, v in template_ix.items() if not k.startswith("@") and k not in ("name", "dataSourceName", "description")}
    indexer.update({"name": f"{prefix}-v2-indexer", "dataSourceName": datasource["name"],
                    "description": f"VIRA knowledge search: {site['displayName']} -> {template_ix['targetIndexName']}"})
    if "--all-types" not in sys.argv:
        config = dict((indexer.get("parameters") or {}).get("configuration") or {})
        config["indexedFileNameExtensions"] = DOCUMENT_TYPES
        indexer["parameters"] = {**(indexer.get("parameters") or {}), "configuration": config}
    print(f"\nPer-user permissions: {', '.join(sorted(datasource['indexerPermissionOptions']))} (copied from PMO)")
    print("File types: " + ("all (except media)" if "--all-types" in sys.argv else f"documents only ({DOCUMENT_TYPES})"))
    print(f"Will create data source '{datasource['name']}' and indexer '{indexer['name']}' "
          f"(index {indexer['targetIndexName']}, skillset {indexer.get('skillsetName')}, schedule {indexer.get('schedule')}).")
    if not apply:
        print("\nPlan only. Run again with --apply to create them.")
        return

    for kind, body in (("datasources", datasource), ("indexers", indexer)):
        status, res = http("PUT", f"{ep}/{kind}/{body['name']}?api-version={API}", s, body)
        if status not in (200, 201, 204):
            raise SystemExit(f"Creating {kind[:-1]} '{body['name']}' failed: HTTP {status} {res.get('error', '')}")
        print(f"Created {kind[:-1]}: {body['name']}")
    http("POST", f"{ep}/indexers/{indexer['name']}/run?api-version={API}", s)
    print("First indexing run started. Check progress with:\n"
          f"   python setup_search_site.py {site_url} --status")


def status_only():
    site_name = re.match(r"https://[^/]+/sites/([^/]+)", sys.argv[1]).group(1)
    name = "sharepoint-" + re.sub(r"[^a-z0-9]+", "-", site_name.lower()).strip("-") + "-v2-indexer"
    ep = os.environ["AZURE_SEARCH_SERVICE_ENDPOINT"].rstrip("/")
    status, res = http("GET", f"{ep}/indexers/{name}/status?api-version={API}", {"api-key": os.environ["AZURE_SEARCH_API_KEY"]})
    last = res.get("lastResult") or {}
    print(f"{name}: {res.get('status')} | last run {last.get('status')} | processed {last.get('itemsProcessed')} | "
          f"failed {last.get('itemsFailed')} | started {last.get('startTime')} | ended {last.get('endTime')}")
    for err in (last.get("errors") or [])[:5]:
        print("   error:", err.get("errorMessage", "")[:200])


if __name__ == "__main__":
    status_only() if "--status" in sys.argv else main()
