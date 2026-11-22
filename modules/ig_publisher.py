"""Instagram Graph API Content Publishing wrapper."""
from __future__ import annotations

import time

import requests

import config


def _url(path: str) -> str:
    return f"{config.IG_API_BASE}/{path.lstrip('/')}"


TRANSIENT_RETRY_DELAYS = [10, 30, 60, 120]  # 合計 220秒、最大 5 回試行
# Meta "Media fetch timeout" 系サブコード: is_transient=false でも実運用上retryで通る
MEDIA_FETCH_SUBCODES = {2207003, 2207020, 2207026, 2207052}


def _is_transient_error(response: requests.Response) -> bool:
    """Meta API の一過性エラー判定。

    - HTTP 5xx: サーバ側一時障害
    - body.error.is_transient=true: Meta 自身が明示
    - code 2 (unexpected error): 典型的な過負荷リトライ対象
    - error_subcode が MEDIA_FETCH_SUBCODES のいずれか: IG側の画像取得タイムアウト。
      Metaは is_transient=false と返すが、実運用ではCloudinary cold cacheやIG側の
      一時的な過負荷が原因でretryで通ることが大半なので、こちらで強制的にretry対象扱い。
    """
    if 500 <= response.status_code < 600:
        return True
    try:
        err = response.json().get("error") or {}
        if err.get("is_transient") is True:
            return True
        if err.get("code") in (1, 2):  # API Unknown / Service Temporarily Unavailable
            return True
        if err.get("error_subcode") in MEDIA_FETCH_SUBCODES:
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _apply_cloudinary_transform(url: str, is_video: bool) -> str:
    """Cloudinary URLに軽量化transformationを挿入。IG側のdownload時間を短縮。

    - 動画: REELSは仕様厳しいので触らない
    - 画像: /image/upload/ の直後に q_auto,f_auto,w_1080/ を挿入（既に変換済みならスキップ）
    """
    if is_video:
        return url
    marker = "/image/upload/"
    idx = url.find(marker)
    if idx == -1:
        return url  # not a Cloudinary image URL
    insert_pos = idx + len(marker)
    after = url[insert_pos:]
    if after.startswith(("q_", "f_", "w_", "c_", "h_", "l_")):
        return url  # already has transformations
    return url[:insert_pos] + "q_auto,f_auto,w_1080/" + after


def _prewarm_url(url: str, timeout: int = 30) -> None:
    """IG呼び出し前にCloudinary側のcacheを温める。失敗しても握り潰し。"""
    try:
        r = requests.get(url, timeout=timeout, stream=True)
        for chunk in r.iter_content(chunk_size=65536):
            if chunk:
                break
        r.close()
        if not r.ok:
            print(f"  [prewarm] non-ok {r.status_code} for {url[:80]}...")
    except Exception as e:  # noqa: BLE001
        print(f"  [prewarm] skipped: {e}")


def _post_with_retry(endpoint: str, data: dict, timeout: int = 60) -> requests.Response:
    """POST with transient-error retry. 最終失敗時は最後のレスポンスをそのまま返す。"""
    last_response: requests.Response | None = None
    for attempt in range(len(TRANSIENT_RETRY_DELAYS) + 1):
        r = requests.post(endpoint, data=data, timeout=timeout)
        if r.ok:
            return r
        last_response = r
        if not _is_transient_error(r):
            return r  # 永続エラー → リトライしない
        if attempt < len(TRANSIENT_RETRY_DELAYS):
            delay = TRANSIENT_RETRY_DELAYS[attempt]
            print(f"  [retry] transient {r.status_code}, waiting {delay}s (attempt {attempt+1}/{len(TRANSIENT_RETRY_DELAYS)})")
            time.sleep(delay)
    return last_response  # type: ignore[return-value]


def create_container(
    media_type: str,
    public_url: str,
    caption: str,
    *,
    alt_text: str = "",
    location_id: str = "",
) -> str:
    """コンテナを作成して creation_id を返す。"""
    endpoint = _url(f"{config.IG_USER_ID}/media")
    is_video = media_type == "VIDEO"
    public_url = _apply_cloudinary_transform(public_url, is_video)
    _prewarm_url(public_url)
    data: dict = {
        "caption": caption,
        "access_token": config.META_ACCESS_TOKEN,
    }
    if is_video:
        data["media_type"] = "REELS"
        data["video_url"] = public_url
        data["share_to_feed"] = "true"
    else:
        data["image_url"] = public_url
        if alt_text:
            data["alt_text"] = alt_text[:1000]
    if location_id:
        data["location_id"] = location_id

    r = _post_with_retry(endpoint, data)
    if not r.ok:
        raise RuntimeError(f"create_container failed: {r.status_code} {r.text}")
    body = r.json()
    cid = body.get("id")
    if not cid:
        raise RuntimeError(f"create_container returned no id: {body}")
    return cid


def create_carousel_item(public_url: str, is_video: bool = False) -> str:
    """カルーセル子要素のコンテナを作成し creation_id を返す。"""
    endpoint = _url(f"{config.IG_USER_ID}/media")
    public_url = _apply_cloudinary_transform(public_url, is_video)
    _prewarm_url(public_url)
    data: dict = {
        "is_carousel_item": "true",
        "access_token": config.META_ACCESS_TOKEN,
    }
    if is_video:
        data["media_type"] = "VIDEO"
        data["video_url"] = public_url
    else:
        data["image_url"] = public_url
    r = _post_with_retry(endpoint, data)
    if not r.ok:
        raise RuntimeError(f"create_carousel_item failed: {r.status_code} {r.text}")
    return r.json()["id"]


def create_carousel_container(children_ids: list[str], caption: str, location_id: str = "") -> str:
    """子ID群をまとめて親カルーセルコンテナを作成。"""
    endpoint = _url(f"{config.IG_USER_ID}/media")
    data: dict = {
        "media_type": "CAROUSEL",
        "children": ",".join(children_ids),
        "caption": caption,
        "access_token": config.META_ACCESS_TOKEN,
    }
    if location_id:
        data["location_id"] = location_id
    r = requests.post(endpoint, data=data, timeout=60)
    if not r.ok:
        raise RuntimeError(f"create_carousel_container failed: {r.status_code} {r.text}")
    return r.json()["id"]


def share_to_story(media_id: str) -> str | None:
    """投稿済み feed メディアをストーリーに共有。失敗しても None を返す（任意機能）。"""
    endpoint = _url(f"{config.IG_USER_ID}/media")
    data = {
        "media_type": "STORIES",
        "media_id": media_id,
        "access_token": config.META_ACCESS_TOKEN,
    }
    try:
        r = requests.post(endpoint, data=data, timeout=30)
        if not r.ok:
            print(f"  [story share] skip: {r.status_code} {r.text[:200]}")
            return None
        story_cid = r.json().get("id")
        publish_endpoint = _url(f"{config.IG_USER_ID}/media_publish")
        p = requests.post(publish_endpoint, data={
            "creation_id": story_cid,
            "access_token": config.META_ACCESS_TOKEN,
        }, timeout=30)
        if p.ok:
            print(f"  [story share] OK: {p.json().get('id')}")
            return p.json().get("id")
    except Exception as e:  # noqa: BLE001
        print(f"  [story share] failed: {e}")
    return None


def search_location_id(query: str) -> str | None:
    """地名から Instagram Location ID を検索。見つからなければ None。"""
    if not query:
        return None
    endpoint = _url(f"{config.IG_USER_ID}/search")
    try:
        r = requests.get(endpoint, params={
            "fields": "name,id",
            "q": query,
            "access_token": config.META_ACCESS_TOKEN,
        }, timeout=20)
        if r.ok:
            data = r.json().get("data", [])
            if data:
                return data[0].get("id")
    except Exception as e:  # noqa: BLE001
        print(f"  [location search] failed: {e}")
    return None


def wait_for_ready(container_id: str, max_wait_sec: int | None = None) -> None:
    """status_code が FINISHED になるまで最大 max_wait_sec 秒、指数バックオフで待機。"""
    if max_wait_sec is None:
        max_wait_sec = config.CONTAINER_MAX_WAIT_SEC
    endpoint = _url(container_id)
    params = {
        "fields": "status_code,status",
        "access_token": config.META_ACCESS_TOKEN,
    }
    waited = 0
    delay = 2
    while waited < max_wait_sec:
        r = requests.get(endpoint, params=params, timeout=30)
        if not r.ok:
            raise RuntimeError(f"wait_for_ready failed: {r.status_code} {r.text}")
        body = r.json()
        status = body.get("status_code")
        if status == "FINISHED":
            return
        if status in {"ERROR", "EXPIRED"}:
            raise RuntimeError(f"container {container_id} status={status}: {body}")
        time.sleep(delay)
        waited += delay
        delay = min(delay * 2, 20)
    raise TimeoutError(
        f"container {container_id} not FINISHED within {max_wait_sec}s"
    )


def publish(container_id: str) -> str:
    """コンテナを公開して Instagram メディア ID を返す。一過性エラーは自動リトライ。"""
    endpoint = _url(f"{config.IG_USER_ID}/media_publish")
    data = {
        "creation_id": container_id,
        "access_token": config.META_ACCESS_TOKEN,
    }
    r = _post_with_retry(endpoint, data)
    if not r.ok:
        raise RuntimeError(f"publish failed: {r.status_code} {r.text}")
    body = r.json()
    pid = body.get("id")
    if not pid:
        raise RuntimeError(f"publish returned no id: {body}")
    return pid


def post_media(
    media_type: str,
    public_url: str,
    caption: str,
    *,
    alt_text: str = "",
    location_id: str = "",
    share_story: bool = True,
) -> str:
    """コンテナ作成→待機→公開を一気通貫で実行し IG メディア ID を返す。"""
    container_id = create_container(
        media_type, public_url, caption,
        alt_text=alt_text, location_id=location_id,
    )
    wait_for_ready(container_id)
    media_id = publish(container_id)
    if share_story:
        share_to_story(media_id)
    return media_id


def post_carousel(
    public_urls: list[str],
    caption: str,
    *,
    location_id: str = "",
    share_story: bool = True,
) -> str:
    """複数画像をカルーセル投稿。"""
    child_ids = [create_carousel_item(u, is_video=False) for u in public_urls]
    # 子要素も READY 待ちが必要
    for cid in child_ids:
        wait_for_ready(cid, max_wait_sec=120)
    parent_id = create_carousel_container(child_ids, caption, location_id=location_id)
    wait_for_ready(parent_id)
    media_id = publish(parent_id)
    if share_story:
        share_to_story(media_id)
    return media_id
