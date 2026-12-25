import unittest
import xml.etree.ElementTree as ET
import base64
import io
import json
import os
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import app as app_module
from app import app, _PSEO_MANIFEST, _PSEO_LANGUAGE_DATA


class VoiceProRoutesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.testing = True
        cls.original_redis = app_module.redis
        app_module.redis = None
        cls.client = app.test_client()

    @classmethod
    def tearDownClass(cls):
        app_module.redis = cls.original_redis

    def test_primary_pages_render(self):
        for path in ('/', '/audio-editor', '/voice-cloning', '/about', '/contact',
                     '/privacy', '/terms', '/disclaimer', '/cookies'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'<html', response.data.lower())

    def test_mobile_and_voice_navigation_targets_exist(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        verification = b'<meta name="0d11889161c5440e9910426804f07eb971ca1819" content="0d11889161c5440e9910426804f07eb971ca1819">'
        self.assertIn(verification, response.data)
        self.assertIn(b'googletagmanager.com/gtm.js?id=GTM-5L9F7FMV', response.data)
        self.assertIn(b'window.dataLayer = window.dataLayer || []', response.data)
        self.assertIn(b'googletagmanager.com/gtag/js?id=AW-18643044300', response.data)
        self.assertIn(b"gtag('config', 'AW-18643044300')", response.data)
        self.assertIn(b"'send_to': 'AW-18643044300/hPbICIO2vdAdEMyP2blF'", response.data)
        self.assertIn(b'id="site-mobile-menu"', response.data)
        self.assertIn(b'aria-controls="site-mobile-menu"', response.data)
        self.assertIn(b'id="studio-guide"', response.data)
        self.assertIn(b'id="app"', response.data)
        self.assertIn(b'href="/languages"', response.data)
        self.assertIn(b'Voice Library', response.data)

    def test_generate_is_free_of_ad_redirects(self):
        html = self.client.get('/').get_data(as_text=True)
        for domain in ('idolizedoffice.com', 'burdensome-border.com'):
            self.assertNotIn(domain, html)
        buttons = re.findall(r'<button id="gen-btn"[^>]+>', html)
        self.assertEqual(len(buttons), 2)  # initial markup and JS-rendered studio
        for button in buttons:
            self.assertIn('onclick="doGenerate()"', button)

    def test_studio_only_offers_supported_locales(self):
        html = self.client.get('/').get_data(as_text=True)
        options = html.split('languages: [', 1)[1].split(']', 1)[0]
        codes = re.findall(r"code: '([^']+)'", options)
        self.assertCountEqual(codes, app_module.SUPPORTED_TTS_LANGUAGES)
        self.assertCountEqual(codes, [entry['code'] for entry in _PSEO_MANIFEST])
        self.assertNotIn('${S.languages.length}', html.split('</main>', 1)[0])

    def test_studio_and_guides_offer_playable_examples(self):
        paths = ['/'] + ['/blog/' + a['slug'] for a in app_module._BLOG_ARTICLES]
        for path in paths:
            with self.subTest(path=path):
                html = self.client.get(path).get_data(as_text=True)
                files = re.findall(r'src="(/samples/[^"]+\.mp3)"', html)
                self.assertTrue(files)
                self.assertIn('<blockquote', html)
                for sample in files:
                    with self.client.get(sample, headers={'Range': 'bytes=0-63'}) as audio:
                        self.assertEqual(audio.status_code, 206)
                        self.assertEqual(audio.mimetype, 'audio/mpeg')
                        self.assertEqual(len(audio.data), 64)

    def test_voice_library_has_its_own_heading_and_no_ad_script(self):
        page = self.client.get('/?view=voices')
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('<title>Voice Library | VoicePro</title>', html)
        self.assertIn('<h1>Voice Library</h1>', html.split('</main>')[0])
        self.assertNotIn('adsbygoogle.js', html)
        self.assertNotIn("navTo('home')", html)
        self.assertNotIn("n$('main-content')", html)

    def test_localized_previews_and_top_ten_models(self):
        for lang in app_module.SUPPORTED_TTS_LANGUAGES:
            with self.subTest(locale=lang):
                self.assertTrue(app_module.SAMPLE_TEXTS.get(lang) or
                                app_module.SAMPLE_TEXTS.get(lang.split('-')[0]))
                expected = [app_module.get_voice(lang, f'{gender}-{slot}')
                            for gender in ('female', 'male') for slot in range(1, 6)]
                self.assertEqual(app_module.STUDIO_MODELS[lang], expected)

    def test_voice_library_preset_settings_pass_api_validation(self):
        html = self.client.get('/').get_data(as_text=True)
        presets = html.split('voices: [', 1)[1].split('],', 1)[0]
        entries = re.findall(
            r"id:\s*'([^']+)'[^\n]+?rate:\s*([\d.]+),\s*pitch:\s*([+-]?\d+),\s*style:\s*'([^']+)'",
            presets)
        self.assertEqual(len(entries), 122)
        self.assertEqual(len(set(row[0] for row in entries)), len(entries))
        for voice, rate, pitch, style in entries:
            with self.subTest(voice=voice):
                app_module.validate_tts_options('hi-IN', voice, rate, pitch, 100, style)

    def test_marathi_and_hindi_share_a_script(self):
        for text, expected in [
            ('पालकांची बैठक बुधवारी सकाळी दहा वाजता आहे.', 'mr-IN'),
            ('तुमचे नाव काय आहे?', 'mr-IN'),
            ('आज घर बंद आहे।', 'mr-IN'),
            ('यह कमरा हर सुबह खाली होता है।', 'hi-IN'),
            ('आवाज़ अच्छी होती है।', 'hi-IN'),
        ]:
            with self.subTest(text=text):
                self.assertEqual(app_module.detect_text_language(text), expected)

    def test_homepage_keeps_visitor_counts_in_private_dashboard(self):
        home = self.client.get('/')
        self.assertEqual(home.status_code, 200)
        self.assertNotIn(b'home-total-users', home.data)
        self.assertNotIn(b'home-today-users', home.data)
        self.assertIn(b"fetch('/stats'", home.data)

        stats = self.client.get('/stats')
        self.assertEqual(stats.status_code, 200)
        self.assertEqual(stats.headers['Cache-Control'], 'no-store')
        self.assertEqual(set(stats.json), {'total', 'today'})

    def test_experimental_voice_page_is_noindex(self):
        response = self.client.get('/voice-cloning')
        self.assertIn('noindex', response.headers.get('X-Robots-Tag', '').lower())
        self.assertIn(b'<meta name="robots" content="noindex, follow">', response.data)
        self.assertNotIn(b'data-ad-slot="auto"', response.data)

    def test_guide_urls_and_legacy_alias(self):
        response = self.client.get('/blog.html')
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers['Location'], '/blog')
        for path in ('/blog', '/blog/what-is-ai-text-to-speech'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(f'rel="canonical" href="https://www.texttoaudiomp3.site{path}"'.encode(), response.data)

    def test_guide_examples_reference_playable_audio(self):
        examples = {
            'free-vs-paid-tts-tools': ('guide-compare-aria.mp3', 'guide-compare-guy.mp3'),
            'elearning-audio-workflow': (
                'guide-lesson-percent-concept.mp3', 'guide-lesson-percent-example.mp3',
                'guide-lesson-percent-check.mp3',
            ),
        }
        for slug, filenames in examples.items():
            with self.subTest(guide=slug):
                page = self.client.get(f'/blog/{slug}')
                self.assertEqual(page.status_code, 200)
                self.assertIn(b'class="sample-transcript"', page.data)
                self.assertEqual(page.data.count(b'<audio controls preload="none"'), len(filenames))
                for filename in filenames:
                    sample_url = f'/samples/{filename}'
                    self.assertIn(f'src="{sample_url}" type="audio/mpeg"'.encode(), page.data)
                    with self.client.get(sample_url) as response:
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.mimetype, 'audio/mpeg')
                        self.assertGreater(len(response.data), 2000)

    def test_ad_tag_is_limited_to_content_pages(self):
        ad_tag = b'googlesyndication.com/pagead/js/adsbygoogle.js'
        for path in ('/about', '/contact', '/privacy', '/cookies', '/terms', '/disclaimer',
                     '/blog', '/languages', '/audio-editor', '/tts/hindi-text-to-speech-india'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(ad_tag, response.data)
        for path in ('/', '/blog/free-vs-paid-tts-tools'):
            with self.subTest(path=path):
                self.assertIn(ad_tag, self.client.get(path).data)

    def test_language_pages_render_and_open_selected_studio_locale(self):
        self.assertTrue(_PSEO_MANIFEST)
        directory = self.client.get('/languages')
        self.assertEqual(directory.status_code, 200)
        self.assertEqual(directory.data.count(b'class="lang-card"'), len(_PSEO_MANIFEST))
        seo_titles = set()
        meta_descriptions = set()
        exercise_count = 0
        for entry in _PSEO_MANIFEST:
            with self.subTest(slug=entry['slug']):
                response = self.client.get(entry['url'])
                studio_url = f"/?language={entry['code']}#app"
                has_example = bool(_PSEO_LANGUAGE_DATA.get(entry['code'], {}).get('example'))
                directory_url = entry['url'] if has_example else studio_url
                self.assertIn(f'href="{directory_url}"'.encode(), directory.data)
                if not has_example:
                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response.headers['Location'], studio_url)
                    continue
                exercise_count += 1
                self.assertEqual(response.status_code, 200)
                self.assertIn(b'<html lang="en">', response.data)
                self.assertIn(f"canonical\" href=\"https://www.texttoaudiomp3.site{entry['url']}\"".encode(), response.data)
                self.assertIn(f"/?language={entry['code']}#app".encode(), response.data)
                self.assertIn(b'id="locale-tts-form"', response.data)
                self.assertIn(b'name="twitter:description"', response.data)
                self.assertNotIn(b'pagead2.googlesyndication.com/pagead/js/adsbygoogle.js', response.data)
                self.assertIn(b'<meta name="robots" content="index, follow, max-image-preview:large">', response.data)
                self.assertNotIn(b'hreflang=', response.data)
                self.assertNotIn(b'aggregateRating', response.data)
                self.assertNotIn(b'royalty-free', response.data)
                title_match = re.search(rb'<title>(.*?)</title>', response.data, re.S)
                description_match = re.search(rb'<meta name="description" content="([^"]*)"', response.data)
                self.assertIsNotNone(title_match)
                self.assertIsNotNone(description_match)
                seo_titles.add(title_match.group(1).strip())
                meta_descriptions.add(description_match.group(1).strip())
                self.assertEqual(response.data.count(b'rel="canonical"'), 1)
                self.assertEqual(len(re.findall(rb'<h1\b', response.data)), 1)
                schema_scripts = re.findall(rb'<script type="application/ld\+json">(.*?)</script>', response.data, re.S)
                self.assertGreaterEqual(len(schema_scripts), 2)
                application_schema = json.loads(schema_scripts[0].decode('utf-8'))
                self.assertEqual(application_schema['@type'], 'SoftwareApplication')
                self.assertEqual(application_schema['offers']['price'], '0')
        self.assertEqual(len(seo_titles), exercise_count)
        self.assertEqual(len(meta_descriptions), exercise_count)
        legacy_index = self.client.get('/tts/', follow_redirects=False)
        self.assertEqual(legacy_index.status_code, 301)
        self.assertEqual(legacy_index.headers['Location'], '/languages')

    def test_contact_form_does_not_claim_to_send_without_email(self):
        response = self.client.get('/contact')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'mailto:rupeshjadyar21@gmail.com', response.data)
        self.assertIn(b'press Send there', response.data)
        self.assertNotIn(b'Your message has been sent', response.data)

    def test_sitemap_has_only_canonical_indexable_pages(self):
        response = self.client.get('/sitemap.xml')
        self.assertEqual(response.status_code, 200)
        root = ET.fromstring(response.data)
        locs = [item.text for item in root.findall('.//{*}loc')]
        self.assertIn('https://www.texttoaudiomp3.site/', locs)
        self.assertIn('https://www.texttoaudiomp3.site/languages', locs)
        expected_indexable = sum(
            bool(_PSEO_LANGUAGE_DATA.get(entry['code'], {}).get('example'))
            for entry in _PSEO_MANIFEST
        )
        self.assertEqual(sum('/tts/' in loc for loc in locs), expected_indexable)
        self.assertIn('https://www.texttoaudiomp3.site/blog', locs)
        self.assertIn('https://www.texttoaudiomp3.site/blog/what-is-ai-text-to-speech', locs)
        self.assertFalse(any('/voice-cloning' in loc or '/blog.html' in loc for loc in locs))

    def test_locale_examples_are_playable_files(self):
        for entry in _PSEO_MANIFEST:
            example = _PSEO_LANGUAGE_DATA[entry['code']].get('example')
            if not example:
                continue
            with self.subTest(locale=entry['code']):
                page = self.client.get(entry['url'])
                self.assertEqual(page.status_code, 200)
                self.assertIn(b'Use edited text', page.data)
                self.assertIn(example['edit']['script'].encode(), page.data)
                for filename in (example['audio'], example['edit']['audio']):
                    self.assertIn(f'src="/samples/{filename}"'.encode(), page.data)
                    with self.client.get(f'/samples/{filename}') as audio:
                        self.assertEqual(audio.status_code, 200)
                        self.assertEqual(audio.mimetype, 'audio/mpeg')
                        self.assertGreater(len(audio.data), 2000)

    def test_xml_sitemap_is_not_a_visible_footer_link(self):
        for path in ('/languages', '/tts/hindi-text-to-speech-india'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(b'href="/sitemap.xml"', response.data)
        self.assertEqual(self.client.get('/sitemap.xml').status_code, 200)

    def test_visitor_statistics_require_opt_in_and_deduplicate_daily(self):
        original_redis = app_module.redis
        app_module.redis = None
        visitor_id = str(uuid.uuid4())
        today = app_module.analytics_now().strftime('%Y-%m-%d')
        before = app_module._LOCAL_ANALYTICS['visitors'].get(today, 0)
        before_total_users = len(app_module._LOCAL_ANALYTICS['unique_visitors'])
        try:
            denied = self.client.post('/analytics/visit', json={'visitor_id': visitor_id})
            self.assertEqual(denied.status_code, 403)
            accepted = self.client.post('/analytics/visit', json={'visitor_id': visitor_id, 'consent': 'accepted'})
            self.assertEqual(accepted.status_code, 204)
            self.assertEqual(accepted.headers['Cache-Control'], 'no-store')
            repeated = self.client.post('/analytics/visit', json={'visitor_id': visitor_id, 'consent': 'accepted'})
            self.assertEqual(repeated.status_code, 204)
            self.assertEqual(app_module._LOCAL_ANALYTICS['visitors'].get(today, 0), before + 1)
            self.assertEqual(len(app_module._LOCAL_ANALYTICS['unique_visitors']), before_total_users + 1)
            metrics = app_module._admin_dashboard_metrics()
            self.assertEqual(metrics['today_visitors'], before + 1)
            self.assertEqual(metrics['total_users'], before_total_users + 1)
        finally:
            app_module.redis = original_redis

    def test_admin_dashboard_requires_configured_basic_auth(self):
        with patch.dict(os.environ, {'ADMIN_DASHBOARD_TOKEN': 'test-dashboard-token'}):
            unauthorized = self.client.get('/admin/dashboard')
            self.assertEqual(unauthorized.status_code, 401)
            self.assertIn('Basic', unauthorized.headers.get('WWW-Authenticate', ''))
            token = base64.b64encode(b'admin:test-dashboard-token').decode('ascii')
            authorized = self.client.get('/admin/dashboard', headers={'Authorization': f'Basic {token}'})
            self.assertEqual(authorized.status_code, 200)
            self.assertIn('noindex', authorized.headers.get('X-Robots-Tag', ''))
            self.assertIn(b'Usage dashboard', authorized.data)
            self.assertLess(authorized.data.index(b'Total Generation'), authorized.data.index(b'Today Generation'))
            self.assertLess(authorized.data.index(b'Today Generation'), authorized.data.index(b'Generations, last 7 days'))
            self.assertIn(b'Approx. all-time users*', authorized.data)
            self.assertIn(b'Users today*', authorized.data)
            alias = self.client.get('/admin_dashboard', headers={'Authorization': f'Basic {token}'})
            self.assertEqual(alias.status_code, 200)
            stats = self.client.get('/admin/dashboard/stats')
            self.assertEqual(stats.status_code, 401)
            private_stats = self.client.get('/admin/dashboard/stats', headers={'Authorization': f'Basic {token}'})
            self.assertEqual(private_stats.status_code, 200)
            self.assertEqual(private_stats.headers['Cache-Control'], 'no-store')
            self.assertIn('total_users', private_stats.json)
            self.assertIn('today_visitors', private_stats.json)
            self.assertEqual(len(private_stats.json['days']), 7)

    def test_admin_dashboard_reads_generation_and_visitor_counters_from_redis(self):
        now = datetime(2026, 11, 23, 12, tzinfo=app_module.ANALYTICS_TZ)
        dates = [(now.date() - timedelta(days=offset)).isoformat() for offset in range(6, -1, -1)]
        redis = Mock()
        pipeline = redis.pipeline.return_value
        pipeline.exec.return_value = (
            ['34667', None, None, None, 2, None, 3, 5, None, None, None, 1, None, 2, 4],
            '12',
        )
        with patch.object(app_module, 'redis', redis), patch.object(app_module, 'analytics_now', return_value=now):
            metrics = app_module._admin_dashboard_metrics()
        pipeline.mget.assert_called_once_with(
            'total_translations',
            *(f'count_{day}' for day in dates),
            *(f'visitors_{day}' for day in dates),
        )
        pipeline.pfcount.assert_called_once_with('unique_visitors_hll')
        self.assertEqual(metrics['total_generations'], 34667)
        self.assertEqual(metrics['today_generations'], 5)
        self.assertEqual(metrics['week_generations'], 10)
        self.assertEqual(metrics['total_users'], 12)
        self.assertEqual(metrics['today_visitors'], 4)
        self.assertEqual(metrics['week_visitors'], 7)
        self.assertEqual(metrics['chart_max'], 5)
        self.assertEqual([day['date'] for day in metrics['days']], dates)

    def test_ads_and_robots_files(self):
        ads = self.client.get('/ads.txt')
        self.assertEqual(ads.status_code, 200)
        self.assertIn(b'google.com, pub-9707682105347147, DIRECT, f08c47fec0942fa0', ads.data)
        robots = self.client.get('/robots.txt')
        self.assertEqual(robots.status_code, 200)
        self.assertIn(b'sitemap.xml', robots.data)

    def test_health_and_public_static_assets(self):
        health = self.client.get('/healthz')
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json, {'status': 'ok'})
        self.assertEqual(health.headers['Cache-Control'], 'no-store')
        for path in ('/static/analytics.js', '/manifest.json', '/service-worker.js', '/favicon.png', '/og-image.png'):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                response.close()
        self.assertEqual(self.client.get('/test-redis').status_code, 404)

    def test_tts_request_validation_rejects_invalid_options(self):
        cases = (
            {'language': 'not-a-locale'},
            {'voice_type': 'unknown-profile'},
            {'rate': 'nan'},
            {'pitch': '11'},
            {'volume': '101'},
            {'style': 'unsupported-style'},
            {'format': 'ogg'},
        )
        for override in cases:
            payload = {
                'text': 'Hello world', 'language': 'en-US', 'voice_type': 'female-1',
                'rate': '1', 'pitch': '0', 'volume': '100', 'style': 'general', 'format': 'mp3',
            }
            payload.update(override)
            with self.subTest(override=override):
                response = self.client.post('/generate', data=payload)
                self.assertEqual(response.status_code, 400)
                self.assertIn('error', response.json)

    def test_generation_rejects_cross_origin_browser_posts(self):
        response = self.client.post(
            '/generate', data={'text': 'Hello'},
            headers={'Origin': 'https://untrusted.example', 'Sec-Fetch-Site': 'cross-site'},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn('Cross-site', response.json['error'])

    def test_provider_endpoints_are_rate_limited(self):
        previous_limit = app_module.TTS_RATE_LIMIT_PER_MINUTE
        previous_buckets = dict(app_module._LOCAL_RATE_BUCKETS)
        app_module.TTS_RATE_LIMIT_PER_MINUTE = 1
        app_module._LOCAL_RATE_BUCKETS.clear()
        try:
            invalid_payload = {'language': 'not-a-locale', 'voice_type': 'female-1'}
            first = self.client.post('/preview-voice', json=invalid_payload)
            second = self.client.post('/preview-voice', json=invalid_payload)
            self.assertEqual(first.status_code, 400)
            self.assertEqual(second.status_code, 429)
            self.assertIn('Retry-After', second.headers)
        finally:
            app_module.TTS_RATE_LIMIT_PER_MINUTE = previous_limit
            app_module._LOCAL_RATE_BUCKETS.clear()
            app_module._LOCAL_RATE_BUCKETS.update(previous_buckets)

    def test_voice_sample_validation_stops_before_provider_calls(self):
        response = self.client.post('/api/clone-voice', data={'text': ''})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json['success'])

    def test_voice_sample_uses_neural_matching_without_an_optional_provider(self):
        profile = {
            'gender': 'male', 'is_male': True, 'voice_type': 'male-1',
            'median_f0': 110.0, 'timbre': 'balanced',
        }

        async def generate_sample(*args, filepath, **kwargs):
            Path(filepath).write_bytes(b'ID3' + bytes(1200))
            return True

        with (
            patch.dict(os.environ, {'CUSTOM_HF_API_URL': '', 'F5_TTS_SPACE': ''}),
            patch.object(app_module, 'IS_VERCEL', True),
            patch.object(app_module, 'EDGE_AVAILABLE', True),
            patch.object(app_module, 'analyze_voice_sample', return_value=profile),
            patch.object(app_module, 'get_xtts_model') as local_model,
            patch('gradio_client.Client') as gradio_client,
            patch.object(app_module, '_generate_edge', AsyncMock(side_effect=generate_sample)) as edge,
        ):
            response = self.client.post('/api/clone-voice', data={
                'reference_audio': (io.BytesIO(b'RIFF' + bytes(64)), 'sample.wav'),
                'text': 'Good morning.',
                'language': 'en-US',
            })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json['success'])
        edge.assert_awaited_once()
        gradio_client.assert_not_called()
        local_model.assert_not_called()


if __name__ == '__main__':
    unittest.main()
