"""Run browser regressions in isolation from other services' top-level imports."""
import subprocess
import sys
import unittest
from pathlib import Path


class BrowserEndpointFixTests(unittest.TestCase):
    def test_fast_download_and_timeout_outcomes(self):
        script = r'''
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from services.browser_controller import BrowserUseUtil

async def exercise():
    browser = SimpleNamespace(downloaded_files=['fast.txt'])
    service = SimpleNamespace(active_downloads={'test': {'status':'started', 'started_at':0}},
        _ensure_browser=AsyncMock(return_value=browser))
    service._monitor_download_completion = lambda key, initial: BrowserUseUtil._monitor_download_completion(service, key, initial)
    with patch('asyncio.sleep', new_callable=AsyncMock):
        # The download completed before the click coroutine returned.
        await BrowserUseUtil._handle_download_async(service, AsyncMock(return_value=None)(), 'test', set())
        assert service.active_downloads['test']['status'] == 'completed'
        assert service.active_downloads['test']['path'] == 'fast.txt'
        service.active_downloads['test'] = {'status':'started', 'started_at':0}
        await BrowserUseUtil._handle_download_async(service, AsyncMock(return_value='direct.txt')(), 'test', set())
        assert service.active_downloads['test']['path'] == 'direct.txt'
        service.active_downloads['test'] = {'status':'started', 'started_at':0}
        await BrowserUseUtil._monitor_download_completion(service, 'test', {'fast.txt'})
        assert service.active_downloads['test']['status'] == 'failed'
        assert 'completed_at' not in service.active_downloads['test']
asyncio.run(exercise())
'''
        result = subprocess.run([sys.executable, '-c', script],
            cwd=Path(__file__).resolve().parents[1] / 'browser_controller',
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_click_timeout_after_completed_link_download_reports_the_file(self):
        script = r'''
import asyncio, os, tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from services.browser_controller import BrowserUseUtil

async def exercise():
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, 'old.txt').write_text('old')
        element = SimpleNamespace(attributes={'href': '/download.txt'}, node_name='a')

        def browser_for(download):
            async def dispatch(event):
                if download:
                    Path(folder, download).write_text('new')
            async def timed_out(**_kwargs):
                raise TimeoutError('Event handler on_ClickElementEvent timed out after 15.0s')
            return SimpleNamespace(
                browser_profile=SimpleNamespace(downloads_path=folder),
                get_dom_element_by_index=AsyncMock(return_value=element),
                event_bus=SimpleNamespace(dispatch=dispatch), timed_out=timed_out)

        import services.browser_controller as module
        original = module.ClickElementEvent
        module.ClickElementEvent = lambda node: SimpleNamespace(event_result=current.timed_out)
        try:
            for download, partial in (('noca-probe.txt', False), ('x.crdownload', True), (None, True)):
                current = browser_for(download)
                service = SimpleNamespace(lock=asyncio.Lock(), session_id='s', _ensure_browser=AsyncMock(return_value=current))
                result = await BrowserUseUtil.click_element(service, 5)
                if partial:
                    # No completed download: the timeout is still an error.
                    assert result.error and 'timed out' in result.error, result
                else:
                    assert not result.error, result
                    assert result.output.endswith(str(Path(folder, 'noca-probe.txt'))), result
        finally:
            module.ClickElementEvent = original
asyncio.run(exercise())
'''
        result = subprocess.run([sys.executable, '-c', script],
            cwd=Path(__file__).resolve().parents[1] / 'browser_controller',
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_session_ids_are_unique_and_unknown_elements_are_404(self):
        script = r'''
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi import HTTPException
import api.session_routes as session_routes
import api.interaction_routes as interaction_routes
from core.lifespan import get_sessions
from services.browser_controller import BrowserUseUtil

class FakeUtil:
    def __init__(self, session_id, browser_args=None):
        self.session_id = session_id
    async def cleanup(self):
        pass

async def exercise():
    with patch.object(session_routes, 'BrowserUseUtil', FakeUtil):
        # Sessions started within the same second used to share an id and replace each other.
        ids = [(await session_routes.initiate_session()).session_id for _ in range(4)]
    assert len(set(ids)) == 4, ids
    assert all(i.isdigit() for i in ids), ids
    assert set(ids) <= set(get_sessions()), (ids, list(get_sessions()))

    browser = SimpleNamespace(get_dom_element_by_index=AsyncMock(return_value=None))
    service = SimpleNamespace(lock=asyncio.Lock(), session_id=ids[0], _ensure_browser=AsyncMock(return_value=browser))
    service.click_element = lambda index: BrowserUseUtil.click_element(service, index)
    interaction_routes.get_session = lambda session_id: service
    try:
        await interaction_routes.click_element(SimpleNamespace(session_id=ids[0], index=99999))
    except HTTPException as error:
        assert error.status_code == 404, (error.status_code, error.detail)
    else:
        raise AssertionError('expected 404')
asyncio.run(exercise())
'''
        result = subprocess.run([sys.executable, '-c', script],
            cwd=Path(__file__).resolve().parents[1] / 'browser_controller',
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_only_definite_indexed_action_rejections_are_marked(self):
        script = r'''
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from api import interaction_routes as routes
from services import browser_controller as module

app = FastAPI()
app.include_router(routes.router)
client = TestClient(app)
service = module.BrowserUseUtil(session_id="test")
dispatch = AsyncMock()
lookup = AsyncMock(return_value=None)
browser = SimpleNamespace(get_dom_element_by_index=lookup, event_bus=SimpleNamespace(dispatch=dispatch))
listed = SimpleNamespace(event_result=AsyncMock())
selected = SimpleNamespace(event_result=AsyncMock(return_value="selected"))

def check(route, status, rejection=None, detail=None, **args):
    response = client.post("/interaction/" + route, json={"session_id":"test", "index":7, **args})
    assert response.status_code == status, (route, response.text)
    assert response.headers.get("X-NOCA-Browser-Rejection") == rejection, (route, response.headers)
    if detail is not None:
        assert response.json() == {"detail":detail}, response.text
    return response.json()

with (
    patch.object(routes, "get_session", side_effect=lambda sid: service if sid == "test" else None),
    patch.object(module.BrowserUseUtil, "_ensure_browser", return_value=browser),
    patch.object(module.BrowserUseUtil, "_clipboard_evaluate", return_value="unexpected") as clipboard,
    patch.object(module, "GetDropdownOptionsEvent", return_value=listed),
    patch.object(module, "SelectDropdownOptionEvent", return_value=selected) as select,
    patch.object(module, "ClickElementEvent", return_value=SimpleNamespace(event_result=AsyncMock())),
):
    check("click_element", 404, session_id="gone", detail="Session not found")
    check("input_text", 422)  # FastAPI schema failure.
    lookup.assert_not_awaited()
    for route, args in (
        ("click_element", {}), ("input_text", {"text":"hello"}),
        ("copy_element_text", {}), ("paste_text", {}),
        ("select_dropdown_option", {"option_index":"Ave"}),
    ):
        check(route, 404, "element_not_found", "Element with index 7 not found", **args)
    check("get_dropdown_options", 404, detail="Element with index 7 not found")

    element = SimpleNamespace(node_name="BUTTON", get_all_children_text=lambda: "")
    lookup.return_value = element
    check("copy_element_text", 422, "no_copyable_text", "No text content found in element with index 7")
    for label in ("Ave", "", "１", "-1", "1.0", " 1"):
        check("select_dropdown_option", 422, "invalid_option_index",
              "Dropdown option index not found", option_index=label)
    dispatch.assert_not_awaited()
    clipboard.assert_not_awaited()

    options = [{"index":0, "text":"St"}, {"index":1, "text":"Ave"}]
    native = {"type":"select", "source":"target", "options":json.dumps(options)}
    listed.event_result.return_value = native
    check("select_dropdown_option", 422, option_index="99")  # Node and result disagree.
    element.node_name = "SELECT"
    check("select_dropdown_option", 422, "invalid_option_index",
          "Dropdown option index not found", option_index="99")
    # ARIA lookups may have clicked the control. Unknown or malformed results
    # cannot establish that the model supplied an invalid index.
    for data in (
        {**native, "type":"aria-combobox", "source":"aria-controls → items"},
        {**native, "type":"custom"}, {**native, "source":"child-depth-1"},
        {**native, "error":"provider failed"}, {"options":options}, None,
        *({**native, "options":bad} for bad in (
            "not JSON", [], [None], [{}], [{"index":0, "text":None}],
            [{"index":False, "text":"St"}], [options[1]], [options[0], options[0]],
        )),
    ):
        listed.event_result.return_value = data
        check("select_dropdown_option", 422, option_index="99")
    select.assert_not_called()

    listed.event_result.return_value = native
    assert check("select_dropdown_option", 200, option_index="1") == {"result":"selected"}
    select.assert_called_once_with(node=element, text="Ave")
    selected.event_result.side_effect = RuntimeError("selection failed")
    check("select_dropdown_option", 500, option_index="1")
    element.get_all_children_text = lambda: "Save"
    check("copy_element_text", 500, detail="Clipboard verification did not match copied text")
    clipboard.side_effect = RuntimeError("paste failed after click")
    check("paste_text", 500)
    assert clipboard.await_count == 2
'''
        result = subprocess.run([sys.executable, '-c', script],
            cwd=Path(__file__).resolve().parents[1] / 'browser_controller',
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_invalid_url_is_a_client_error(self):
        script = r'''
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from services.browser_controller import BrowserUseUtil

async def exercise():
    for message, expected in (("{'code': -32000, 'message': 'Cannot navigate to invalid URL'}", 422),
                              ("net::ERR_CONNECTION_REFUSED", 500)):
        async def fail(**_kwargs):
            raise RuntimeError(message)
        import services.browser_controller as module
        original = module.NavigateToUrlEvent
        module.NavigateToUrlEvent = lambda url: SimpleNamespace(event_result=fail)
        try:
            browser = SimpleNamespace(event_bus=SimpleNamespace(dispatch=AsyncMock()))
            service = SimpleNamespace(lock=asyncio.Lock(), _ensure_browser=AsyncMock(return_value=browser))
            result = await BrowserUseUtil.go_to_url(service, "not a url")
        finally:
            module.NavigateToUrlEvent = original
        assert result.status_code == expected and result.error, (message, result)
    service = SimpleNamespace(lock=asyncio.Lock(), _ensure_browser=AsyncMock())
    assert (await BrowserUseUtil.go_to_url(service, "")).status_code == 422
    # A ValueError while starting the browser (say, a bad CDP port) is the service's fault.
    service = SimpleNamespace(lock=asyncio.Lock(),
        _ensure_browser=AsyncMock(side_effect=ValueError("Port could not be cast to integer value")))
    assert (await BrowserUseUtil.go_to_url(service, "https://example.com")).status_code == 500
asyncio.run(exercise())
'''
        result = subprocess.run([sys.executable, '-c', script],
            cwd=Path(__file__).resolve().parents[1] / 'browser_controller',
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_download_task_retention_and_cleanup(self):
        script = r'''
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from services.browser_controller import BrowserUseUtil

async def exercise():
    for outcome in ("completed", "failed", "cancelled", "cleared"):
        release = asyncio.Event()
        async def click(browser, element):
            await release.wait()
            if outcome == "failed":
                raise RuntimeError("download failed")
            return "download.txt"

        browser = SimpleNamespace(
            downloaded_files=[], _downloads_watchdog=None,
            get_dom_element_by_index=AsyncMock(return_value=SimpleNamespace(
                attributes={"download": "", "href": "download.txt"}, node_name="a")))
        service = SimpleNamespace(
            session_id="test", lock=asyncio.Lock(), active_downloads={},
            _ensure_browser=AsyncMock(return_value=browser), _perform_download_click=click)
        service._handle_download_async = lambda *args: BrowserUseUtil._handle_download_async(service, *args)
        result = await BrowserUseUtil.click_element(service, 1)
        assert not result.error, result.error
        download_id, info = next(iter(service.active_downloads.items()))
        task = info["_task"]
        await asyncio.sleep(0)
        assert not task.done()
        status = await BrowserUseUtil.get_download_status(service, download_id)
        listing = await BrowserUseUtil.get_all_downloads(service)
        assert "_task" not in status.output
        assert all("_task" not in item for item in listing.output)
        json.dumps(status.output)
        json.dumps(listing.output)
        if outcome == "cancelled":
            task.cancel()
        elif outcome == "cleared":
            service.active_downloads.clear()
            task.cancel()
        else:
            release.set()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        assert "_task" not in service.active_downloads.get(download_id, {})
        if outcome in ("completed", "failed"):
            assert service.active_downloads[download_id]["status"] == outcome
        if outcome == "completed":
            browser.downloaded_files = ["download.txt"]
            listing = await BrowserUseUtil.get_all_downloads(service)
            assert listing.output[0]["path"] == "download.txt"
            json.dumps(listing.output)
asyncio.run(exercise())
'''
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1] / "browser_controller",
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_current_state_preserves_screenshot(self):
        script = r'''
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from api import state_routes
from services.browser_controller import BrowserOpsResult

app = FastAPI()
app.include_router(state_routes.router)
client = TestClient(app)
state = {"url": "https://example.test", "title": "Example", "tabs": []}
for screenshot in ("/9j/test-base64-image", None):
    operation = AsyncMock(return_value=BrowserOpsResult(output=state, screenshot=screenshot))
    with patch.object(state_routes, "get_session", return_value=SimpleNamespace(get_current_state=operation)):
        response = client.post("/state/get_current_state", json={"session_id": "test"})
        assert response.status_code == 200, response.text
        assert response.json() == {"result": state, "screenshot": screenshot}
        operation.assert_awaited_once_with()
with patch.object(state_routes, "get_session", return_value=None):
    response = client.post("/state/get_current_state", json={"session_id": "missing"})
    assert response.status_code == 404, response.text
operation = AsyncMock(return_value=BrowserOpsResult(error="capture failed"))
with patch.object(state_routes, "get_session", return_value=SimpleNamespace(get_current_state=operation)):
    response = client.post("/state/get_current_state", json={"session_id": "test"})
    assert response.status_code == 500, response.text
    assert response.json() == {"detail": "capture failed"}
operation = AsyncMock(return_value=BrowserOpsResult(output="Page text"))
with patch.object(state_routes, "get_session", return_value=SimpleNamespace(get_page_content=operation)):
    response = client.post("/state/get_page_content", json={"session_id": "test"})
    assert response.status_code == 200, response.text
    assert response.json() == {"result": "Page text"}
'''
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1] / "browser_controller",
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_event_results_and_client_errors(self):
        script = r'''
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from services import browser_controller as module
from fastapi import FastAPI
from fastapi.testclient import TestClient
from api import navigation_routes, interaction_routes, download_routes

async def exercise():
    data = {"options": json.dumps([{"index": 0, "text": "Red"}, {"index": 1, "text": "Blue"}])}
    options = SimpleNamespace(event_result=AsyncMock(return_value=data))
    selected = SimpleNamespace(event_result=AsyncMock(return_value={"value": "b"}))
    browser = SimpleNamespace(event_bus=SimpleNamespace(dispatch=AsyncMock()),
        get_dom_element_by_index=AsyncMock(return_value=object()),
        _downloads_watchdog=None, downloaded_files=[])
    service = SimpleNamespace(lock=asyncio.Lock(), _ensure_browser=AsyncMock(return_value=browser), active_downloads={})
    with patch.object(module, "GetDropdownOptionsEvent", return_value=options), patch.object(module, "SelectDropdownOptionEvent", return_value=selected) as select:
        result = await module.BrowserUseUtil.get_dropdown_options(service, 3)
        assert result.output == data and not result.error
        options.event_result.assert_awaited_with(raise_if_any=True)
        result = await module.BrowserUseUtil.select_dropdown_option(service, 3, "1")
        assert result.output == {"value": "b"} and not result.error
        assert select.call_args.kwargs["text"] == "Blue"
        result = await module.BrowserUseUtil.select_dropdown_option(service, 3, "99")
        assert result.status_code == 422 and result.error
        assert select.call_count == 1
        for malformed in (None, [], {}, {"options": None}, {"options": "not-json"}):
            options.event_result.return_value = malformed
            result = await module.BrowserUseUtil.select_dropdown_option(service, 3, "1")
            assert result.status_code == 422 and result.error, (malformed, result)
            assert select.call_count == 1
        options.event_result.return_value = {
            "options": [None, {}, {"index": 1}, {"index": 1, "text": None}]
        }
        result = await module.BrowserUseUtil.select_dropdown_option(service, 3, "1")
        assert result.status_code == 422 and result.error
        assert select.call_count == 1
        options.event_result.return_value = json.dumps(data)
        result = await module.BrowserUseUtil.select_dropdown_option(service, 3, "1")
        assert result.output == {"value": "b"} and not result.error
        assert select.call_count == 2
        options.event_result.side_effect = RuntimeError("provider failed")
        result = await module.BrowserUseUtil.get_dropdown_options(service, 3)
        assert result.error and "provider failed" in result.error
    # Preserve the existing scheme support: forward URLs unchanged to the browser.
    urls = ("http://example.test", "https://example.test", "file:///C:/tmp/test.html", "data:text/html,test", "about:blank")
    navigation = SimpleNamespace(event_result=AsyncMock(return_value=None))
    with patch.object(module, "NavigateToUrlEvent", return_value=navigation) as navigate:
        for url in urls:
            result = await module.BrowserUseUtil.go_to_url(service, url)
            assert not result.error, result.error
            navigate.assert_called_with(url=url)
            navigation.event_result.assert_awaited_with(raise_if_any=True, raise_if_none=False)
    cdp = SimpleNamespace(send_raw=AsyncMock(return_value={"targetId":"new-tab"}))
    # Dispatch completion is not handler success. Every event-backed operation
    # must retrieve its result, including handlers that legitimately return None.
    for event_name, method, args in (
        ("GoBackEvent", "go_back", ()),
        ("RefreshEvent", "refresh", ()),
        ("TypeTextEvent", "input_text", (3, "test")),
        ("ScrollEvent", "scroll", (0, 100)),
        ("ScrollEvent", "scroll", (100, 0)),
        ("ScrollToTextEvent", "scroll_to_text", ("test",)),
    ):
        for failure in (None, RuntimeError("handler failed")):
            event = SimpleNamespace(event_result=AsyncMock(return_value=None, side_effect=failure))
            with patch.object(module, event_name, return_value=event):
                result = await getattr(module.BrowserUseUtil, method)(service, *args)
                assert bool(result.error) == (failure is not None), (method, result)
                event.event_result.assert_awaited_with(raise_if_any=True, raise_if_none=False)
    browser.get_or_create_cdp_session = AsyncMock(return_value=SimpleNamespace(cdp_client=cdp))
    event = SimpleNamespace(event_result=AsyncMock(side_effect=RuntimeError("click handler failed")))
    with patch.object(module, "ClickElementEvent", return_value=event):
        result = await module.BrowserUseUtil.paste_text(service, 3)
        assert result.error and "click handler failed" in result.error
        try:
            await module.BrowserUseUtil._perform_download_click(service, browser, object())
        except RuntimeError as exc:
            assert str(exc) == "click handler failed"
        else:
            raise AssertionError("download click hid handler failure")
    event = SimpleNamespace(event_result=AsyncMock(return_value={"path":"download.txt"}))
    with patch.object(module, "ClickElementEvent", return_value=event):
        assert await module.BrowserUseUtil._perform_download_click(service, browser, object()) == "download.txt"
    browser.get_browser_state_summary = AsyncMock(return_value=SimpleNamespace(tabs=[]))
    service._is_linux_shared_cdp_mode = lambda: False
    with patch.object(module.asyncio, "sleep", new_callable=AsyncMock):
        for url in (*urls, None):
            result = await module.BrowserUseUtil.create_new_tab(service, url)
            assert not result.error, result.error
            cdp.send_raw.assert_awaited_with("Target.createTarget", {"url": url or "about:blank"})
    for method in (module.BrowserUseUtil.get_download_status, module.BrowserUseUtil.get_download_progress):
        result = await method(service, "absent")
        assert result.status_code == 404 and result.error
    event = SimpleNamespace(event_result=AsyncMock(side_effect=RuntimeError("navigation failed")))
    with patch.object(module, "NavigateToUrlEvent", return_value=event):
        result = await module.BrowserUseUtil.go_to_url(service, "https://example.test")
        assert result.error and "navigation failed" in result.error

asyncio.run(exercise())
app = FastAPI()
for routes in (navigation_routes, interaction_routes, download_routes):
    app.include_router(routes.router)
client = TestClient(app)
for routes, method, path, body, status in (
    (navigation_routes, "go_back", "/navigation/go_back", {}, 500),
    (navigation_routes, "refresh", "/navigation/refresh", {}, 500),
    (interaction_routes, "select_dropdown_option", "/interaction/select_dropdown_option", {"index":3,"option_index":"99"}, 422),
    (download_routes, "get_download_status", "/download/get_status", {"download_id":"absent"}, 404),
    (download_routes, "get_download_progress", "/download/get_progress", {"download_id":"absent"}, 404),
):
    service = SimpleNamespace(**{method: AsyncMock(return_value=module.BrowserOpsResult(error="test", status_code=status))})
    with patch.object(routes, "get_session", return_value=service):
        response = client.post(path, json={"session_id":"test", **body})
        assert response.status_code == status, response.text
for method in ("go_to_url", "create_new_tab"):
    for url in ("http://example.test", "https://example.test", "file:///C:/tmp/test.html", "data:text/html,test", "about:blank"):
        operation = AsyncMock(return_value=module.BrowserOpsResult(output="ok"))
        with patch.object(navigation_routes, "get_session", return_value=SimpleNamespace(**{method:operation})):
            response = client.post("/navigation/"+method, json={"session_id":"test", "url":url})
            assert response.status_code == 200, response.text
            operation.assert_awaited_once_with(url)
    operation = AsyncMock(return_value=module.BrowserOpsResult(error="navigation failed", status_code=409))
    with patch.object(navigation_routes, "get_session", return_value=SimpleNamespace(**{method:operation})):
        response = client.post("/navigation/"+method, json={"session_id":"test", "url":"https://example.test"})
        assert response.status_code == 409, response.text
        assert response.json() == {"detail":"navigation failed"}
        operation.assert_awaited_once_with("https://example.test")
print("Browser event and HTTP status regressions passed")
'''
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1] / "browser_controller",
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_clipboard_focus_verification_and_javascript_errors(self):
        script = r'''
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from services.browser_controller import BrowserUseUtil

async def exercise():
    evaluate = AsyncMock(side_effect=[{'result':{'value':'https://fixture.test'}},
        {'result':{'value':True}}, {'exceptionDetails':{'exception':{'description':'NotAllowedError'}}}])
    front, grant = AsyncMock(), AsyncMock()
    browser = SimpleNamespace(agent_focus=SimpleNamespace(session_id='tab', cdp_client=SimpleNamespace(send=SimpleNamespace(
        Page=SimpleNamespace(bringToFront=front), Browser=SimpleNamespace(grantPermissions=grant), Runtime=SimpleNamespace(evaluate=evaluate)))))
    service = SimpleNamespace(lock=asyncio.Lock(), _ensure_browser=AsyncMock(return_value=browser))
    service._clipboard_evaluate = lambda browser, expression: BrowserUseUtil._clipboard_evaluate(service, browser, expression)
    result = await BrowserUseUtil.clear_clipboard(service)
    assert result.error and 'NotAllowedError' in result.error
    front.assert_awaited_once_with(session_id='tab')
    assert grant.call_args.kwargs['params']['origin'] == 'https://fixture.test'
    evaluate.side_effect = [{'result':{'value':'https://fixture.test'}}, {'result':{'value':True}}, {'result':{'value':'stale text'}}]
    result = await BrowserUseUtil.clear_clipboard(service)
    assert result.error and 'verification' in result.error
    evaluate.side_effect = [{'result':{'value':'https://fixture.test'}}, {'result':{'value':True}}, {'result':{'value':''}}]
    result = await BrowserUseUtil.clear_clipboard(service)
    assert not result.error and result.output == 'Clipboard cleared'
    evaluate.side_effect = [{'exceptionDetails':{'text':'execution context gone'}}]
    result = await BrowserUseUtil.get_clipboard(service)
    assert result.error and 'execution context gone' in result.error
asyncio.run(exercise())
'''
        result = subprocess.run([sys.executable, '-c', script],
            cwd=Path(__file__).resolve().parents[1] / 'browser_controller',
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_clipboard_uses_cdp_session_pool_and_copy_status_codes(self):
        script = r'''
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from fastapi import HTTPException
from services.browser_controller import BrowserUseUtil
import api.interaction_routes as routes

async def exercise():
    # browser-use 0.11 has no agent_focus; the focused tab comes from get_or_create_cdp_session().
    evaluate = AsyncMock(side_effect=[{'result':{'value':'https://fixture.test'}},
        {'result':{'value':True}}, {'result':{'value':'Set status'}}])
    front = AsyncMock()
    session = SimpleNamespace(session_id='tab', cdp_client=SimpleNamespace(send=SimpleNamespace(
        Page=SimpleNamespace(bringToFront=front), Browser=SimpleNamespace(grantPermissions=AsyncMock()),
        Runtime=SimpleNamespace(evaluate=evaluate))))
    element = SimpleNamespace(get_all_children_text=lambda: 'Set status')
    browser = SimpleNamespace(get_or_create_cdp_session=AsyncMock(return_value=session),
                              get_dom_element_by_index=AsyncMock(return_value=element))
    service = SimpleNamespace(lock=asyncio.Lock(), _ensure_browser=AsyncMock(return_value=browser))
    service._clipboard_evaluate = lambda browser, expression: BrowserUseUtil._clipboard_evaluate(service, browser, expression)
    result = await BrowserUseUtil.copy_element_text(service, 3)
    assert not result.error and 'Set status' in result.output, result
    front.assert_awaited_once_with(session_id='tab')

    # Client mistakes are 4xx through the route, not 500.
    routes.get_session = lambda session_id: service
    service.copy_element_text = lambda index: BrowserUseUtil.copy_element_text(service, index)
    for found, expected in ((SimpleNamespace(get_all_children_text=lambda: ''), 422), (None, 404)):
        browser.get_dom_element_by_index = AsyncMock(return_value=found)
        try:
            await routes.copy_element_text(SimpleNamespace(session_id='s', index=7))
        except HTTPException as error:
            assert error.status_code == expected, (error.status_code, error.detail)
        else:
            raise AssertionError('expected HTTP %d' % expected)
asyncio.run(exercise())
'''
        result = subprocess.run([sys.executable, '-c', script],
            cwd=Path(__file__).resolve().parents[1] / 'browser_controller',
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
