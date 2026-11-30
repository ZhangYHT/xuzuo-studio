"""Music recovery against generated DOM only; no platform or account access."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from workbench.douyin import DouyinPublisher
from workbench.publisher_types import PublicationPaused


HTML = """<!doctype html><meta charset=utf-8>
<style>[hidden]{display:none!important}.music-item{padding:8px}button{padding:8px}
.semi-sidesheet{position:fixed;top:0;right:0;background:white;min-width:350px}</style>
<div data-testid=caption role=textbox contenteditable=true>生成文案</div>
<button data-testid=music-open>选择音乐</button><div data-testid=selected-music></div>
<div class='semi-sidesheet music-side-sheet-generated' hidden><div class=semi-sidesheet-content>
<button class=semi-sidesheet-close></button><button role=tab aria-selected=true>卡点</button>
<input type=search><div id=tracks></div></div></div>
<button id=publish>发布</button>
<script>
const $=s=>document.querySelector(s),panel=$('.semi-sidesheet');
window.state={opens:0,uses:0,closes:0,hovers:[],submits:0,chosen:''};
window.mode='normal';
function row(name){const el=document.createElement('div');el.className='music-item';el.dataset.testid='music-track';
el.innerHTML='<h3 data-testid=music-title></h3><button>使用</button>';el.querySelector('h3').textContent=name;
el.onmouseenter=()=>{state.hovers.push(name);if(mode==='always-block'||mode==='block-once'&&state.opens===1)el.querySelector('button').disabled=true;};
el.querySelector('button').onclick=()=>{state.uses++;state.chosen=name;$('[data-testid=selected-music]').textContent=name;if(mode!=='accepted-open')panel.hidden=true;};return el;}
function render(){ $('#tracks').replaceChildren(row(mode==='duplicate'?'生成卡点乙':'生成卡点甲'),row('生成卡点乙')); }
$('[data-testid=music-open]').onclick=()=>{state.opens++;panel.hidden=false;render();};
$('.semi-sidesheet-close').onclick=()=>{state.closes++;panel.hidden=true;};
$('#publish').onclick=()=>state.submits++;
window.insertBeforeCandidates=()=>$('#tracks').prepend(row('重绘插入曲'));
</script>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = HTML.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html;charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class MusicRecoveryDOMTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.playwright = sync_playwright().start()
        # WINDOWS ACCOUNT-LOCKOUT GUARD: keep this exact Chromium feature disabled.
        cls.browser = cls.playwright.chromium.launch(channel='chrome', headless=True,
            args=['--disable-features=AutofillAiWalletPrivatePasses', '--disable-background-networking',
                  '--disable-quic', '--proxy-server=http://127.0.0.1:9', '--proxy-bypass-list=127.0.0.1;localhost',
                  '--host-resolver-rules=EXCLUDE 127.0.0.1, EXCLUDE localhost, MAP * ~NOTFOUND'])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()

    def setUp(self):
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.url = f'http://127.0.0.1:{self.http.server_port}'
        self.page.goto(self.url)
        self.page.set_default_timeout(1000)
        self.publisher = DouyinPublisher(Path.cwd() / 'output/tests/unlaunched-music-dom',
            base_url=self.url, timeout_ms=1000)

    def tearDown(self):
        self.assertEqual(self.page.evaluate('state.submits'), 0)
        self.context.close()

    def choose(self, mode='normal'):
        self.page.evaluate('(mode) => window.mode=mode', mode)
        with patch('workbench.douyin.random.choice', side_effect=lambda values: values[-1]) as draw:
            result = self.publisher._music(self.page, '卡点')
        self.assertEqual(draw.call_count, 1)
        self.assertEqual(result, {'name': '生成卡点乙', 'category': '卡点'})
        return self.page.evaluate('state')

    def test_unnamed_scoped_close_closes_the_original_drawer(self):
        self.page.get_by_test_id('music-open').click()
        self.publisher._dismiss_music(self.page)
        self.assertTrue(self.page.locator('.semi-sidesheet').is_hidden())
        self.assertEqual(self.page.evaluate('state.closes'), 1)

    def test_rows_inserted_after_the_draw_do_not_change_the_song(self):
        original = self.publisher._available_music_rows

        def redraw(page, rows):
            candidates = original(page, rows)
            page.evaluate('insertBeforeCandidates()')
            return candidates

        self.publisher._available_music_rows = redraw
        state = self.choose()
        self.assertEqual(state['chosen'], '生成卡点乙')
        self.assertEqual(state['uses'], 1)

    def test_apply_accepted_with_open_drawer_reads_back_without_clicking_twice(self):
        state = self.choose('accepted-open')
        self.assertEqual((state['opens'], state['uses'], state['closes']), (1, 1, 1))

    def test_first_interaction_timeout_retries_the_same_song(self):
        state = self.choose('block-once')
        self.assertEqual((state['opens'], state['uses']), (2, 1))
        self.assertEqual(state['hovers'], ['生成卡点乙', '生成卡点乙'])

    def test_second_interaction_timeout_is_a_local_pause_with_safe_diagnostics(self):
        self.page.evaluate("window.mode='always-block'")
        with patch('workbench.douyin.random.choice', side_effect=lambda values: values[-1]) as draw:
            with self.assertRaises(PublicationPaused) as caught:
                self.publisher._music(self.page, '卡点')
        self.assertEqual(caught.exception.code, 'music_interaction_timeout')
        self.assertEqual(caught.exception.diagnostic['retry_count'], 1)
        self.assertEqual(caught.exception.diagnostic['music_name'], '生成卡点乙')
        self.assertEqual(draw.call_count, 1)
        state = self.page.evaluate('state')
        self.assertEqual(state['hovers'], ['生成卡点乙', '生成卡点乙'])
        self.assertEqual((state['opens'], state['uses']), (2, 0))

    def test_duplicate_song_names_pause_locally_before_any_use_click(self):
        self.page.evaluate("window.mode='duplicate'")
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._music(self.page, '卡点')
        self.assertEqual(caught.exception.code, 'music_unconfirmed')
        self.assertEqual(self.page.evaluate('state.uses'), 0)

    def test_closed_editor_is_reported_without_retrying_a_different_page(self):
        editor = self.context.new_page()
        editor.goto(self.url)
        original = self.publisher._available_music_rows

        def close_editor(page, rows):
            candidates = original(page, rows)
            page.close()
            return candidates

        self.publisher._available_music_rows = close_editor
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._music(editor, '卡点')
        self.assertEqual(caught.exception.code, 'editor_connection_interrupted')
        self.assertEqual(caught.exception.diagnostic['retry_count'], 0)
        self.assertEqual(self.context.pages, [self.page])
        self.assertEqual(self.page.evaluate('state.opens'), 0)


if __name__ == '__main__':
    unittest.main()
