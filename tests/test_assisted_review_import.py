"""在临时目录中合成审核材料和答案，不依赖本机的历史批次。"""
import csv
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'src')]
import import_assisted_review as importer
from memesense.data.assisted_review_import import validate, read_rows


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def build_batches(outputs):
    """模拟首批 24 条及其余六批共 127 条，所有批次共用旧版基线。"""
    first = outputs / 'msairs_human_review_batch01_v1/coordinator'
    remaining = outputs / 'msairs_remaining_assisted_review_v1'
    for folder in (first, remaining):
        folder.mkdir(parents=True)
        (folder / 'labels.yaml').write_text(
            'version: intent-calibration-v2\nlabels: [agree, thank, apologize, uncertain]\n',
            encoding='utf-8',
        )

    baseline = []
    for n, size in enumerate((24, 22, 21, 21, 21, 21, 21), start=1):
        if n == 1:
            folder = first
            prelabels = outputs / 'msairs_batch01_assisted_review_v1/assistant_prelabels_24.csv'
        else:
            folder = remaining / f'batch{n:02d}'
            folder.mkdir()
            prelabels = folder / 'assistant_prelabels.csv'

        queue, suggestions = [], []
        for i in range(size):
            sid = f'M{len(baseline) + 1:04d}'
            sample = dict(sample_id=sid, template_id=f'T{n:04d}', image_path=f'{sid}.png')
            baseline.append(dict(**sample, intent_label='agree', label_schema_version='intent-draft-v1'))
            queue.append(dict(**sample, priority='P0', annotation_origin='TEST_ONLY'))
            suggestions.append(dict(
                sample_id=sid, label_schema_version='intent-calibration-v2',
                suggested_label='thank' if i % 2 == 0 else 'apologize',
                suggested_reason=f'测试预标 {sid}',
            ))
        (folder / 'review_queue.json').write_text(json.dumps(queue), encoding='utf-8')
        write_csv(prelabels, suggestions)
    write_csv(outputs / 'msairs_pilot_20261016/intent_trial_v1/meme_index_annotated.csv', baseline)


class AssistedReviewTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        build_batches(self.folder / 'outputs')
        self.source = self.folder / 'TEST_ONLY.csv'

    def prepared(self, batch):
        with patch.object(importer, 'ROOT', self.folder):
            expected, base, labels, _ = importer.load_batch(batch)
        rows = deepcopy(expected)
        for r in rows:
            r.update(human_label='uncertain', human_note='TEST_ONLY, "quoted"\nline',
                     human_review_status='reviewed', reviewer_id='TEST_ONLY')
        return expected, base, labels, rows

    def test_all_seven_batches_and_versions(self):
        seen = set()
        for n in range(1, 8):
            with self.subTest(batch=n):
                expected, base, labels, rows = self.prepared(f'batch{n:02d}')
                write_csv(self.source, rows)
                result, counts = validate(self.source, expected, base, labels)
                self.assertEqual(counts['pending'], 0)
                self.assertEqual(counts['reviewed'], len(rows))
                self.assertEqual(len(result), len(rows))
                if n == 1:
                    self.assertNotIn('review_batch_id', result[0])
                else:
                    self.assertEqual(result[0]['review_batch_id'], f'batch{n:02d}')
                self.assertEqual(result[0]['baseline_intent_label'], 'agree')
                self.assertEqual(result[0]['assistant_prelabel'], 'thank')
                self.assertEqual(result[0]['human_label'], 'uncertain')
                self.assertEqual(result[0]['label_schema_version'], 'intent-calibration-v2')
                self.assertEqual(result[0]['baseline_label_schema_version'], 'intent-draft-v1')
                for r, source in zip(result, rows, strict=True):
                    self.assertNotIn(r['sample_id'], seen)
                    seen.add(r['sample_id'])
                    for k, v in source.items():
                        self.assertEqual(r[k], v)
        self.assertEqual(len(seen), 151)

    def test_reject_tampering_and_bad_status(self):
        expected, base, labels, original = self.prepared('batch02')
        changes = {
            'assistant_reference_viewed': 'false', 'assistant_prelabel': 'apologize',
            'assistant_prelabel_reason': 'changed', 'label_schema_version': 'intent-draft-v1',
            'review_batch_id': 'batch03', 'template_id': 'T9999',
            'human_label': 'bad', 'human_note': '', 'reviewer_id': '',
            'msairs_reference_viewed': 'yes', 'human_review_status': 'pending',
        }
        for key, value in changes.items():
            with self.subTest(key=key):
                rows = deepcopy(original)
                rows[0][key] = value
                write_csv(self.source, rows)
                with self.assertRaises(ValueError):
                    validate(self.source, expected, base, labels)
        for rows in [original[:-1], original + [original[0]]]:
            write_csv(self.source, rows)
            with self.assertRaises(ValueError):
                validate(self.source, expected, base, labels)

    def test_partial_check_and_cli_no_overwrite(self):
        expected, base, labels, rows = self.prepared('batch01')
        rows[0].update(human_note='', human_review_status='pending')
        write_csv(self.source, rows)
        self.assertEqual(validate(self.source, expected, base, labels, False)[1]['pending'], 1)
        with self.assertRaises(ValueError):
            validate(self.source, expected, base, labels)

        # 子进程通过 _bootstrap.py 的位置确定数据根目录。只复制入口，仍加载仓库源码。
        scripts = self.folder / 'scripts'
        scripts.mkdir()
        for name in ('_bootstrap.py', 'import_assisted_review.py'):
            shutil.copyfile(ROOT / 'scripts' / name, scripts / name)
        output = self.folder / 'imported_TEST_ONLY'

        def run_cli(*args):
            return subprocess.run(
                [sys.executable, 'scripts/import_assisted_review.py', '--batch', 'batch01',
                 '--input', str(self.source), '--output-dir', str(output), *args],
                cwd=self.folder, env={**os.environ, 'PYTHONPATH': str(ROOT / 'src')},
                capture_output=True,
            )

        check = run_cli('--check-only')
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertFalse(output.exists())
        self.assertEqual(run_cli().returncode, 1)
        self.assertFalse(output.exists())

        rows[0].update(human_note='TEST_ONLY', human_review_status='reviewed')
        write_csv(self.source, rows)
        first = run_cli()
        self.assertEqual(first.returncode, 0, first.stderr)
        reviewed = output / 'reviewed_batch.csv'
        saved = reviewed.read_bytes()
        self.assertEqual(len(read_rows(reviewed)), 24)
        self.assertEqual((output / 'original_export.csv').read_bytes(), self.source.read_bytes())
        self.assertEqual(run_cli().returncode, 1)
        self.assertEqual(saved, reviewed.read_bytes())


if __name__ == '__main__':
    unittest.main()
