"""Clock rollback and damaged historical ledgers must not reopen paid quota."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_broker import AgentBroker,BrokerError
from runtime_support import atomic_json,read_artifact


class BudgetClockTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.ledger=Path(temporary.name)/'ledger.json'
        self.broker=AgentBroker(self.ledger)
        self.enterContext(patch.dict('os.environ',{'CORTEX_DAILY_MODEL_CALLS':'2'}))

    def reserve(self,day):
        with patch('agent_broker.datetime') as clock:
            clock.now.return_value=datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
            self.broker.reserve_daily_call()

    def test_clock_rollback_cannot_reset_existing_budget(self):
        self.reserve('2026-11-06')
        before=self.ledger.read_bytes()
        with self.assertRaisesRegex(BrokerError,'clock moved') as failure:
            self.reserve('2026-11-05')
        self.assertEqual(failure.exception.status,503)
        self.assertEqual(self.ledger.read_bytes(),before)
        self.reserve('2026-11-06')
        with self.assertRaises(BrokerError) as failure:self.reserve('2026-11-06')
        self.assertEqual(failure.exception.status,429)

    def test_only_valid_past_day_rolls_over(self):
        atomic_json(self.ledger,{'day':'2026-11-05','calls':2})
        self.reserve('2026-11-06')
        self.assertEqual(read_artifact(self.ledger),{'day':'2026-11-06','calls':1})

    def test_invalid_date_and_counter_fail_before_mutating_even_on_new_day(self):
        cases=[{}, {'day':'nonsense','calls':1},{'day':'20261105','calls':1},
               {'day':None,'calls':1},{'day':'2026-11-05','calls':True},
               {'day':'2026-11-05','calls':-1},{'day':'2026-11-05','calls':'3'}]
        for value in cases:
            with self.subTest(value=value):
                atomic_json(self.ledger,value)
                before=self.ledger.read_bytes()
                with self.assertRaisesRegex(BrokerError,'ledger is corrupt'):self.reserve('2026-11-06')
                self.assertEqual(self.ledger.read_bytes(),before)

    def test_bad_daily_limit_is_explicit_and_does_not_write_ledger(self):
        for value in ('0','-3','invalid'):
            with self.subTest(value=value),patch.dict('os.environ',{'CORTEX_DAILY_MODEL_CALLS':value}):
                with self.assertRaisesRegex(BrokerError,'configuration is invalid'):self.reserve('2026-11-06')
                self.assertFalse(self.ledger.exists())


if __name__=='__main__':unittest.main()
