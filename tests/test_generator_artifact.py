"""Exercise the two-file Pages bundle without a network, CSV, API, or deployment."""

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HTML = "lottery_generator_ui.html"
JS = "lottery_generator_web.js"


class GeneratorArtifactTests(unittest.TestCase):
    def setUp(self):
        # Mirror the copy list, never run the workflow or interpolate its shell.
        workflow = (ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
        prepare = workflow.split("- name: Prepare deployment files", 1)[1].split("- name:", 1)[0]
        files = re.findall(r"^\s*cp (\S+) deploy/$", prepare, re.M)
        self.assertCountEqual(files, [HTML, JS])
        self.assertIn("destination_dir: tools/lottery/generator", workflow)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bundle = Path(tmp.name) / "tools/lottery/generator"
        self.bundle.mkdir(parents=True)
        for name in files:
            shutil.copyfile(ROOT / name, self.bundle / name)
        self.html = (self.bundle / HTML).read_text(encoding="utf-8")

    def node(self, source):
        result = subprocess.run(
            ["node", "-e", source], cwd=self.bundle, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_page_offers_only_random_picks_without_snapshot_claims(self):
        self.assertEqual(re.findall(r'<script src="([^"]+)"', self.html), [JS])
        self.assertIn("Random picks only", self.html)
        self.assertIn("No draw history", self.html)
        self.assertIn("entertainment", self.html.lower())
        self.assertNotRegex(self.html.lower(), r"data-mode=|data.driven|thai.aware|weighted|historical|"
                            r"years covered|date range|360\+|2010|auspicious|lucky|fetch\(")
        for asset in (self.html, (self.bundle / JS).read_text(encoding="utf-8")):
            self.assertNotRegex(asset.lower(), r"cryptograph|zero bias|mathematically fair|"
                                r"360\+|2010-2026|3\+ years|better odds")

    def test_no_input_and_empty_fixtures_report_the_actual_fallback(self):
        self.node(r"""
            const assert = require('node:assert/strict');
            const Generator = require('./lottery_generator_web.js');
            Math.random = () => 0;
            for (const data of [undefined, null, {}, {first:{hot:[]}}, {first:{hot:'123456'}},
                                {first:{hot:['bad']}}, {unknown:{hot:['123456']}}]) {
                const generator = new Generator(data);
                const info = generator.getInfo();
                assert.deepEqual(Object.keys(info.modes), ['pure_random']);
                assert.equal(info.historicalData, undefined);
                const result = generator.generateDataDriven();
                assert.equal(result.mode, 'pure_random');
                assert.equal(result.first, '000000');
                assert.equal(result.second.split(',').length, 5);
                assert.equal(generator.generateThaiAware().mode, 'pure_random');
            }
        """)

    def test_explicit_fixture_still_drives_the_optional_library_path(self):
        self.node(r"""
            const assert = require('node:assert/strict');
            const Generator = require('./lottery_generator_web.js');
            Math.random = () => 0;
            const generator = new Generator({first: {hot: ['123456']}});
            assert.equal(generator.generatePureRandom().first, '000000');
            assert.ok(generator.getInfo().modes.data_driven);
            const result = generator.generateDataDriven();
            assert.equal(result.mode, 'data_driven');
            assert.equal(result.first, '123456');
            const short = new Generator({
                last2: {hot: ['123407']}, last3f: {hot: ['1']}, last3b: {hot: ['032']},
            }).generateDataDriven();
            assert.equal(short.last2, '07');
            assert.equal(short.last3f, '001');
            assert.equal(short.last3b, '032');
        """)

    def test_packaged_page_runs_standalone_and_updates_on_repeated_clicks(self):
        self.node(r"""
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const vm = require('node:vm');
            const html = fs.readFileSync('lottery_generator_ui.html', 'utf8');
            const elements = {};
            for (const [,id] of html.matchAll(/ id="([^"]+)"/g)) {
                elements[id] = {
                    classList: new Set(),
                    addEventListener(event, handler) { this[event] = handler; },
                };
            }
            const document = {
                getElementById(id) { return elements[id]; },
                addEventListener(event, handler) { this[event] = handler; },
            };
            const page = vm.createContext({document});
            for (const [,file,inline] of html.matchAll(/<script(?: src="([^"]+)")?>([\s\S]*?)<\/script>/g)) {
                vm.runInContext(file ? fs.readFileSync(file, 'utf8') : inline, page);
            }
            if (document.DOMContentLoaded) document.DOMContentLoaded();
            for (const digit of ['0', '9']) {
                vm.runInContext('Math.random = () => ' + (digit === '0' ? '0' : '0.99999999'), page);
                elements.generateBtn.click();
                assert.ok(elements.results.classList.has('show'));
                assert.equal(elements.first.textContent, digit.repeat(6));
                assert.equal(elements.last2.textContent, digit.repeat(2));
                assert.equal(elements.last3f.textContent, digit.repeat(3));
                assert.equal(elements.last3b.textContent, digit.repeat(3));
                assert.deepEqual(elements.second.textContent.match(/\d{6}/g), Array(5).fill(digit.repeat(6)));
                assert.deepEqual(elements.third.textContent.match(/\d{6}/g), Array(10).fill(digit.repeat(6)));
            }
        """)
