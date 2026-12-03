import json, os, sqlite3
from unittest.mock import patch
import tests.test_follow_delivery as legacy
from deploy.qq_follow_send import deliver_once

class DeliveryIdentityTests(legacy.FollowDeliveryTests):
    def deliver(self, chat, receipt="receipt"):
        return deliver_once(call=lambda p:self.call(chat,p),sender=lambda body:receipt)
    def seen(self):
        arg=dict(action="pending",scope=self.base["scope"],topic=self.base["topic"])
        item,=legacy.execute_paths(json.dumps(arg),self.state,self.knowledge,100)["items"]
        result=legacy.execute_paths(json.dumps(dict(self.base,action="seen",token=item["token"])),self.state,self.knowledge,100)
        self.assertEqual(result["status"],"seen")

    def test_two_checks_for_same_release_produce_one_push(self):
        chat=self.prepare_update()
        self.assertEqual(self.deliver(chat)["accepted"],1)
        self.review("new-evidence-same-version","v2")
        self.assertEqual(self.deliver(chat)["claimed"],0)
        self.seen()

    def test_unknown_not_retried_after_new_check_or_new_connection(self):
        chat=self.prepare_update()
        self.assertEqual(self.deliver(chat,None)["unknown"],1)
        self.review("second-check","v2")
        other=legacy.Conversation(self.root/"no-cli-after-restart",self.knowledge)
        other.follow_db=self.state
        self.assertEqual(self.deliver(other)["claimed"],0)

    def test_real_rollback_and_reupgrade_are_distinct(self):
        chat=self.prepare_update()
        self.assertEqual(self.deliver(chat)["accepted"],1)
        self.seen()
        self.review("verified-rollback","v1")
        self.assertEqual(self.deliver(chat)["accepted"],1)
        self.seen()
        self.review("verified-reupgrade","v2")
        self.assertEqual(self.deliver(chat)["accepted"],1)
        self.review("still-v2","v2")
        self.assertEqual(self.deliver(chat)["claimed"],0)

    def test_follow_again_uses_current_baseline_and_new_generation(self):
        chat=self.prepare_update()
        self.assertEqual(self.deliver(chat)["accepted"],1)
        for action in ("unfollow","follow"):
            legacy.execute_paths(json.dumps(dict(self.base,action=action)),self.state,self.knowledge,100)
        self.assertEqual(self.deliver(chat)["claimed"],0)
        self.review("new-generation-v3","v3")
        self.assertEqual(self.deliver(chat)["accepted"],1)
        with sqlite3.connect(self.state) as db:
            self.assertEqual(db.execute("select count(distinct generation) from release_follow_delivery_event").fetchone()[0],2)

    def test_rollout_cutoff_does_not_backfill(self):
        chat=self.prepare_update()
        with patch.dict(os.environ,{"PA_FOLLOW_DELIVERY_CUTOFF":"100"}):
            self.assertEqual(self.deliver(chat)["claimed"],0)
