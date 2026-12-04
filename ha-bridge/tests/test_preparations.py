"""Calendar planning uses explicit source quotes, dates and child mappings."""
import importlib.util
from datetime import date
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('preparations', Path(__file__).parents[1] / 'custom_components/aula_bridge/preparations.py')
prep = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prep)


class PreparationTests(unittest.TestCase):
    def setUp(self):
        self.source = {'title':'Fagdag d. 10/12', 'messages':[{'text':'Tag idrætstøj på hjemmefra.'}], 'source_id':'aula-thread-123'}
        self.row = dict(child_id='school', activity_date='2026-12-10', date_quote='10/12', task_quote='Tag idrætstøj på hjemmefra.', summary='Læg idrætstøj frem')
        self.result = dict(status='ok', relevance='action', uncertainties=[], preparations=[self.row])

    def plans(self):
        return prep.plan_reminders(self.source, self.result, ['school'], {'school':{}}, date(2026,12,4))

    def test_time_and_source_marker(self):
        plan, = self.plans()
        self.assertEqual(plan['start'], '2026-12-09T16:00:00+01:00')
        self.assertEqual(plan['end'], '2026-12-09T17:00:00+01:00')
        self.assertEqual(plan['marker'],'[Aula:thread:123]')

    def test_wrong_date_and_unknown_child_fail_closed(self):
        for values in ({'activity_date':'2026-12-11'},{'child_id':'other'},{'task_quote':'Husk støvler'}):
            with self.subTest(values=values):
                self.result['preparations']=[dict(self.row, **values)]
                with self.assertRaises(ValueError):
                    self.plans()

    def test_incomplete_or_uncertain_source(self):
        self.result['uncertainties']=['Hvilken klasse?']
        self.assertEqual(self.plans(), [])

    def test_deadline_is_not_an_activity(self):
        self.result['preparations']=[]
        self.result['actions']=[{'text':'Svar senest 10/12','deadline':'2026-12-10'}]
        self.assertEqual(self.plans(), [])
