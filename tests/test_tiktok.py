import unittest
from helpers import fresh_store

class TikTokCalendar(unittest.TestCase):
    def test_draft_filter(self):
        s = fresh_store()
        p = s.create_post('tiktok', 'A callback checklist')
        self.assertEqual([x['id'] for x in s.list_posts(platform='tiktok')], [p['id']])
        self.assertNotIn('tiktok', s.PUBLISHERS)
