"""
Metadata-service client: Pennsieve auth, model id resolution, and loading a
payload (records + relationships) into a dataset in dependency order.

Auth: PENNSIEVE_SESSION_TOKEN, else PENNSIEVE_API_KEY + PENNSIEVE_API_SECRET
exchanged for a Cognito access token, else the compute node's SESSION_TOKEN
(the run owner's session, renewed with REFRESH_TOKEN). All api2 calls carry
the Origin header.
"""
import http.client
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("cde_importer.client")

ORIGIN = "https://app.pennsieve.net"

# Transient statuses worth retrying (WAF/gateway 403 under burst, throttling, 5xx).
# All writes are idempotent by key, so a retry cannot double-write.
RETRY_CODES = {403, 429, 500, 502, 503, 504}
MAX_ATTEMPTS = 8
# Seconds between write requests. A rapid burst can trip the api2 authorizer's
# dataset-role lookup into a transient denial that is cached for minutes.
PACE = float(os.environ.get("PENNSIEVE_PACE", "0.1"))
# Max records / relationships per POST: small enough to commit under the API
# Gateway 30s integration timeout when the metadata DB is slow.
BATCH = int(os.environ.get("PENNSIEVE_BATCH", "500"))
TIMEOUT = 120

# Each catalog model's key FIELDS. The metadata-service derives a record id by
# hashing ALL x-pennsieve-key props, so a composite key must be supplied in full
# for record batches AND relationship lookups.
KEY = {"cde": ("cde_key",),
       "form": ("form_key",),
       "bundle": ("bundle_key",),
       "concept": ("concept_key",),
       "provenance": ("source_key",),
       "cde_classification": ("cde_key", "steward_org", "context", "sub_context", "population"),
       "bundle_classification": ("bundle_key", "steward_org", "context", "sub_context", "population"),
       "form_classification": ("form_key", "steward_org", "context", "sub_context", "population")}
POST_ORDER = ("provenance", "cde", "form", "bundle", "concept",
              "cde_classification", "bundle_classification", "form_classification")
# Relationship batches: (label, source model, target model, payload key).
RELATIONSHIPS = (
    ("CLASSIFIES", "cde_classification", "cde", "CLASSIFIES_cde"),
    ("CLASSIFIES", "bundle_classification", "bundle", "CLASSIFIES_bundle"),
    ("CLASSIFIES", "form_classification", "form", "CLASSIFIES_form"),
    ("PART_OF", "cde", "form", "PART_OF_form"),
    ("PART_OF", "cde", "bundle", "PART_OF_bundle"),
    ("REPRESENTS", "cde", "concept", "REPRESENTS"),
    ("SOURCED_FROM", "cde", "provenance", "SOURCED_FROM_cde"),
    ("SOURCED_FROM", "form", "provenance", "SOURCED_FROM_form"),
    ("SOURCED_FROM", "bundle", "provenance", "SOURCED_FROM_bundle"),
    ("SOURCED_FROM", "cde_classification", "provenance", "SOURCED_FROM_cde_classification"),
    ("SOURCED_FROM", "bundle_classification", "provenance", "SOURCED_FROM_bundle_classification"),
    ("SOURCED_FROM", "form_classification", "provenance", "SOURCED_FROM_form_classification"),
)


class AuthError(Exception):
    pass


class ApiError(Exception):
    def __init__(self, label, code, body):
        super().__init__(f"{label} -> {code}: {body[:400]}")
        self.label, self.code, self.body = label, code, body


def get_token(api, env=os.environ, renew=False):
    """An access token from the first credentials found. renew=True asks for a
    fresh one: only the compute node's session can be renewed (REFRESH_TOKEN);
    the other sources return what they always return."""
    tok = env.get("PENNSIEVE_SESSION_TOKEN")
    if tok:
        return tok.strip()
    key, secret = env.get("PENNSIEVE_API_KEY"), env.get("PENNSIEVE_API_SECRET")
    if key and secret:
        return _initiate_auth(api, "USER_PASSWORD_AUTH", {"USERNAME": key, "PASSWORD": secret})
    # Compute nodes no longer pass a node API key; a processor gets the run
    # owner's session as SESSION_TOKEN / REFRESH_TOKEN instead.
    tok, refresh = env.get("SESSION_TOKEN"), env.get("REFRESH_TOKEN")
    if renew and refresh:
        return _initiate_auth(api, "REFRESH_TOKEN_AUTH", {"REFRESH_TOKEN": refresh.strip()})
    if tok:
        return tok.strip()
    raise AuthError("Set PENNSIEVE_SESSION_TOKEN, or PENNSIEVE_API_KEY + PENNSIEVE_API_SECRET "
                    "(on a compute node, SESSION_TOKEN is set for the run).")


def _initiate_auth(api, flow, params):
    cfg = json.load(urllib.request.urlopen(f"{api}/authentication/cognito-config", timeout=TIMEOUT))
    client_id = cfg["tokenPool"]["appClientId"]
    region = cfg["region"]
    body = json.dumps({"AuthParameters": params, "AuthFlow": flow, "ClientId": client_id}).encode()
    req = urllib.request.Request(
        f"https://cognito-idp.{region}.amazonaws.com/", data=body,
        headers={"Content-Type": "application/x-amz-json-1.1",
                 "X-Amz-Target": "AWSCognitoIdentityProviderService.InitiateAuth"})
    res = json.load(urllib.request.urlopen(req, timeout=TIMEOUT))
    return res["AuthenticationResult"]["AccessToken"]


# Cognito access tokens live one hour; refresh before that so a long run
# (a full re-sync re-versions tens of thousands of records) never crosses it.
TOKEN_MAX_AGE = 50 * 60
AUTH_CODES = {401, 403}


class Auth:
    """A token that renews itself: proactively after TOKEN_MAX_AGE, and on demand
    when a request is refused with 401/403. Pass an Auth wherever a token is
    accepted; api2_headers reads its current value."""

    def __init__(self, api, env=os.environ, max_age=TOKEN_MAX_AGE, clock=time.time):
        self.api, self.env, self.max_age, self.clock = api, env, max_age, clock
        self._token, self._issued = None, 0.0

    @property
    def token(self):
        if self._token is None or self.clock() - self._issued > self.max_age:
            self.refresh()
        return self._token

    def refresh(self):
        self._token = get_token(self.api, self.env, renew=self._token is not None)
        self._issued = self.clock()
        log.info("token %s", "renewed" if self._issued else "obtained")
        return self._token

    def __str__(self):
        return self.token


def _refresher(token):
    return getattr(token, "refresh", None)


def api2_headers(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
            "Accept": "application/json", "Origin": ORIGIN}


def urlopen_retry(make_req, label, sleep=time.sleep, attempts=MAX_ATTEMPTS, on_auth_error=None):
    """urlopen with a request timeout and exponential backoff on transient gateway
    statuses and network stalls. On 401/403, on_auth_error() (a token refresh) is
    called once before the next attempt. Returns the response body text."""
    refreshed = False
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(make_req(), timeout=TIMEOUT) as r:
                return r.read().decode()
        except urllib.error.HTTPError as e:
            msg = e.read().decode()
            if e.code in AUTH_CODES and on_auth_error and not refreshed and attempt < attempts:
                log.warning("retry %d after %d with a renewed token: %s", attempt, e.code, label)
                on_auth_error()
                refreshed = True
                continue
            if e.code in RETRY_CODES and attempt < attempts:
                wait = min(2 ** attempt, 60)
                log.warning("retry %d after %d (wait %ss): %s", attempt, e.code, wait, label)
                sleep(wait)
                continue
            raise ApiError(label, e.code, msg) from e
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, ConnectionError) as e:
            # URLError wraps most socket failures, but a connection the server closes
            # mid-request surfaces as http.client.RemoteDisconnected (an HTTPException
            # and a ConnectionResetError), so catch that family too.
            if attempt < attempts:
                wait = min(2 ** attempt, 60)
                log.warning("retry %d after network error (wait %ss): %s: %s", attempt, wait, label, type(e).__name__)
                sleep(wait)
                continue
            raise


def get_json(url, token, label=None):
    raw = urlopen_retry(lambda: urllib.request.Request(url, headers=api2_headers(token)),
                        label or "GET " + url.split("?")[0], on_auth_error=_refresher(token))
    return json.loads(raw) if raw else {}


def post(url, token, payload, pace=None):
    data = json.dumps(payload).encode()
    body = urlopen_retry(
        lambda: urllib.request.Request(url, data=data, headers=api2_headers(token), method="POST"),
        "POST " + url.split("?")[0], on_auth_error=_refresher(token))
    time.sleep(PACE if pace is None else pace)
    return body


def switch_org(api, token, org_node):
    """v1 session org switch: the writing identity's active org must be the catalog
    workspace. Not needed for an org-scoped API key."""
    url = (f"{api}/session/switch-organization?organization_id={urllib.parse.quote(org_node, safe='')}"
           f"&api_key={urllib.parse.quote(token, safe='')}")
    urlopen_retry(lambda: urllib.request.Request(url, method="PUT"), "switch-org")


def resolve_models(api2, token, dataset_q):
    """name -> model id for the dataset. /metadata/models returns [{"model":{...}}], flat-tolerant."""
    models = get_json(f"{api2}/metadata/models?dataset_id={dataset_q}", token, "GET models")
    out = {}
    for x in models or []:
        m = x.get("model", x)
        if m.get("name"):
            out[m["name"]] = m.get("id")
    return out


def search_records(api2, token, dataset_q, model_id, page_size=500):
    """Yield every record of a model: {id, model_version, value, ...}."""
    cursor = None
    while True:
        url = f"{api2}/metadata/models/{model_id}/records/search?dataset_id={dataset_q}&page_size={page_size}"
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor, safe="")
        raw = urlopen_retry(lambda: urllib.request.Request(url, data=b"{}", headers=api2_headers(token), method="POST"),
                            "POST records/search", on_auth_error=_refresher(token))
        page = json.loads(raw) if raw else {}
        recs = page.get("records") or []
        yield from recs
        cursor = page.get("cursor")
        if not cursor or not recs:
            return


def record_relationships(api2, token, dataset_q, record_id, page_size=1000):
    """Yield (direction, relationship_type, record) for every edge of a record,
    direction being "inbound" or "outbound" and record the other end."""
    cursor = None
    while True:
        url = f"{api2}/metadata/records/{record_id}/relationships?dataset_id={dataset_q}&page_size={page_size}"
        if cursor:
            url += "&cursor=" + urllib.parse.quote(cursor, safe="")
        page = get_json(url, token, "GET record relationships")
        rels = page.get("relationships") or {}
        n = 0
        for direction in ("inbound", "outbound"):
            for item in rels.get(direction) or []:
                n += 1
                if item.get("deleted_at"):
                    continue
                yield direction, item.get("relationship_type"), item.get("record") or {}
        cursor = page.get("cursor") or page.get("next_cursor")
        if not cursor or n == 0:
            return


def connect(api2, token, dataset_node):
    """-> (url-quoted dataset id, {model name: model id})."""
    dataset_q = urllib.parse.quote(dataset_node, safe="")
    return dataset_q, resolve_models(api2, token, dataset_q)


def chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def dedupe_records(recs, key_fields):
    """The metadata-service rejects batches with duplicate keys; last writer wins."""
    seen, out = set(), []
    for r in recs:
        k = tuple(r.get(f) for f in key_fields)
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


def key_object(model, val):
    """The key object the metadata-service re-hashes to resolve a record: a scalar
    for single-key models, or a {field: value} dict for composite keys."""
    fields = KEY[model]
    if isinstance(val, dict):
        return {f: val[f] for f in fields}
    return {fields[0]: val}


def _sig(val):
    return tuple(sorted(val.items())) if isinstance(val, dict) else val


def dedupe_pairs(pairs):
    seen, out = set(), []
    for s, t in pairs:
        k = (_sig(s), _sig(t))
        if k in seen:
            continue
        seen.add(k)
        out.append((s, t))
    return out


def post_data(api2, token, dataset_q, model_ids, payload, post_fn=post, batch=None):
    """Load one payload (records + relationships) into the dataset, models in
    dependency order, relationships after all records. Returns the counts posted
    per model and per relationship batch."""
    batch = batch or BATCH
    posted = {"records": {}, "relationships": {}}
    for m in POST_ORDER:
        recs = dedupe_records(payload.get(m) or [], KEY[m])
        if not recs:
            continue
        if m not in model_ids:
            raise KeyError(f"dataset has no model named {m!r}")
        for chunk in chunks(recs, batch):
            post_fn(f"{api2}/metadata/models/{model_ids[m]}/records?dataset_id={dataset_q}",
                    token, {"records": chunk})
        posted["records"][m] = len(recs)
        log.info("[ok] %s: %d records", m, len(recs))

    rels = payload.get("_rels") or {}
    for label, src, tgt, key in RELATIONSHIPS:
        pairs = dedupe_pairs(rels.get(key) or [])
        if not pairs:
            continue
        rr = [{"source_record": key_object(src, s), "target_record": key_object(tgt, t),
               "relationship_type": label} for s, t in pairs]
        for chunk in chunks(rr, batch):
            post_fn(f"{api2}/metadata/relationships?dataset_id={dataset_q}", token,
                    {"source_model_id": model_ids[src], "target_model_id": model_ids[tgt],
                     "record_relationships": chunk})
        posted["relationships"][key] = len(rr)
        log.info("[ok] %s %s->%s: %d", label, src, tgt, len(rr))
    return posted
