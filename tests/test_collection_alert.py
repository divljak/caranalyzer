from datetime import datetime, timedelta, timezone
import io
import unittest
from contextlib import redirect_stdout, redirect_stderr

from scripts import collection_alert as ca

NOW = datetime(2026, 11, 17, 10, 30, tzinfo=timezone.utc)


def run(hours_ago, conclusion='success', title='Daily collection (VPS)', status='completed', url='https://x/run/1'):
    return {'createdAt': (NOW - timedelta(hours=hours_ago)).isoformat(), 'conclusion': conclusion,
            'displayTitle': title, 'status': status, 'url': url}


class EvaluateRuns(unittest.TestCase):
    def test_recent_success_is_healthy(self):
        self.assertIsNone(ca.evaluate_runs([run(2)], NOW))

    def test_old_success_is_stale(self):
        self.assertIn('no daily collection run', ca.evaluate_runs([run(30)], NOW)['reason'])

    def test_verify_success_does_not_count(self):
        v = run(1, title='Daily collection (manual, verify only)')
        self.assertIsNotNone(ca.evaluate_runs([v], NOW))

    def test_latest_failure_is_reported_with_link(self):
        verdict = ca.evaluate_runs([run(3, 'failure', url='https://x/run/9'), run(30)], NOW)
        self.assertIn('failure', verdict['reason'])
        self.assertEqual(verdict['url'], 'https://x/run/9')

    def test_in_progress_run_reported(self):
        verdict = ca.evaluate_runs([run(1, conclusion='', status='in_progress')], NOW)
        self.assertIn('in_progress', verdict['reason'])

    def test_empty(self):
        self.assertIsNotNone(ca.evaluate_runs([], NOW))


TRACKED = ca.tracked_models()


def report(missing=()):
    return {'market_panel': {'coverage': {'tracked': len(TRACKED), 'read': len(TRACKED) - len(missing),
                                          'missing': list(missing)}}}


class Coverage(unittest.TestCase):
    def check(self, runs, reports):
        return ca.evaluate_coverage(runs, NOW, TRACKED, lambda r: reports.get(r['url']))

    def test_31_of_35_is_partial_and_names_the_missing_models(self):
        verdict = self.check([run(3, 'failure', url='a')], {'a': report(TRACKED[:4])})
        self.assertEqual(35, len(TRACKED))
        self.assertIn('31 of 35 tracked models read today', verdict['reason'])
        for key in TRACKED[:4]:
            self.assertIn(key, verdict['reason'])
        self.assertEqual('a', verdict['url'])

    def test_the_fallback_completing_the_day_is_healthy(self):
        runs = [run(3, 'failure', url='a'), run(1, url='b')]
        self.assertIsNone(self.check(runs, {'a': report(TRACKED[:4]), 'b': report()}))

    def test_a_report_without_coverage_counts_the_models_it_shows(self):
        old = {'market_panel': {'already_observed': TRACKED[:30], 'models': [{'model_key': TRACKED[30]}]}}
        self.assertIn('31 of 35', self.check([run(2, url='a')], {'a': old})['reason'])

    def test_no_report_no_run_and_verify_runs(self):
        self.assertIn('no run report', self.check([run(2, url='a')], {})['reason'])
        self.assertIn('no daily run today', self.check([run(30, url='a')], {'a': report()})['reason'])
        verify = run(1, title='Daily collection (manual, verify only)', url='v')
        self.assertIn('0 of 35', self.check([verify], {'v': report()})['reason'])

    def test_report_download_uses_the_runs_diagnostics_artifact(self):
        commands = []

        def runner(command, **kwargs):
            commands.append(command)
            folder = command[command.index('--dir') + 1]
            with open(folder + '/collection.json', 'w') as handle:
                handle.write('{"market_panel": {}}')
        self.assertEqual({'market_panel': {}}, ca.gh_report({'databaseId': 7}, runner))
        self.assertIn('daily-collection-diagnostics-7', commands[0])

        def missing(command, **kwargs):
            raise ca.subprocess.CalledProcessError(1, command)
        self.assertIsNone(ca.gh_report({'databaseId': 7}, missing))


class Main(unittest.TestCase):
    ENV = {'TELEGRAM_BOT_TOKEN': 'SECRET-TOKEN', 'TELEGRAM_CHAT_ID': '-100, -200'}

    def call(self, argv, env=None, runs=(), sender=None, missing=()):
        sent = []
        out, err = io.StringIO(), io.StringIO()
        def fake(token, chat, text):
            sent.append((token, chat, text)); return True
        with redirect_stdout(out), redirect_stderr(err):
            code = ca.main(argv, env if env is not None else self.ENV, NOW, lambda: list(runs), sender or fake,
                           lambda r: report(missing))
        return code, sent, out.getvalue() + err.getvalue()

    def test_failure_sends_to_first_chat_with_link(self):
        code, sent, _ = self.call(['failure', '--run-url', 'https://x/run/5'])
        self.assertEqual(code, 0)
        self.assertEqual(sent[0][:2], ('SECRET-TOKEN', '-100'))
        self.assertIn('FAILED', sent[0][2]); self.assertIn('https://x/run/5', sent[0][2])

    def test_dry_run_sends_nothing_and_needs_no_secrets(self):
        code, sent, out = self.call(['failure', '--run-url', 'u', '--dry-run'], env={})
        self.assertEqual((code, sent), (0, []))
        self.assertIn('DRY RUN', out)

    def test_missing_secrets_named_not_valued(self):
        code, sent, out = self.call(['failure'], env={'TELEGRAM_BOT_TOKEN': 'SECRET-TOKEN'})
        self.assertEqual(code, 2); self.assertIn('TELEGRAM_CHAT_ID', out); self.assertNotIn('SECRET-TOKEN', out)

    def test_stale_healthy_sends_nothing(self):
        code, sent, _ = self.call(['stale'], runs=[run(2)])
        self.assertEqual((code, sent), (0, []))

    def test_stale_alerts(self):
        code, sent, _ = self.call(['stale'], runs=[run(30)])
        self.assertEqual(code, 0); self.assertIn('no successful daily collection', sent[0][2])

    def test_partial_coverage_alerts_even_after_a_successful_run(self):
        code, sent, _ = self.call(['stale'], runs=[run(2)], missing=TRACKED[:4])
        self.assertEqual((0, 1), (code, len(sent)))
        self.assertIn('PARTIAL', sent[0][2])
        self.assertIn('31 of 35', sent[0][2])

    def test_stale_and_partial_share_one_message(self):
        code, sent, _ = self.call(['stale'], runs=[run(2, 'failure')], missing=TRACKED[:1])
        self.assertEqual(1, len(sent))
        self.assertIn('no successful daily collection', sent[0][2])
        self.assertIn('34 of 35', sent[0][2])

    def test_send_error_never_leaks_token(self):
        def boom(*a): raise RuntimeError('https://api.telegram.org/botSECRET-TOKEN/x')
        code, _, out = self.call(['failure'], sender=boom)
        self.assertEqual(code, 1); self.assertNotIn('SECRET-TOKEN', out)


if __name__ == '__main__':
    unittest.main()
