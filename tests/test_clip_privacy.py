# -*- coding: utf-8 -*-
"""P1 修复 D5：clip_privacy.should_skip / classify 的验证码 / 卡号 / 密钥检测与排除开关。

发现的真 bug（已在 shotbox/clip_privacy.py 里最小修复，见下方 test_bare_four_digit_otp...）：
  _OTP_RE 原为 `^\\s*\\d[\\d\\s\\-]{3,9}\\d\\s*$`，模块顶部注释写明设计意图是「4-11 位纯数字/
  带分隔」，但 {3,9} 使得匹配所需的最短原始字符数是 1+3+1=5——一个不带任何分隔符的裸 4 位
  验证码（如 "1234"，长度正好 4）因此永远匹配不上，classify() 对它返回 None、should_skip()
  从不拦截。带分隔的 4 位（如 "12 34"）反而因为多出的分隔符凑够 5 字符而能匹配，行为不一致。
  修复：把下限从 3 改为 2（`{2,9}`），最短原始字符数变成 1+2+1=4，与注释一致；上限/其余分支不受影响。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import unittest

from shotbox import clip_privacy as CP

# 通过 entities.py 同款 Luhn 算法验证过的测试卡号（4111111111111111 是业界通用的 Visa 测试号）
VALID_CARD = "4111111111111111"
INVALID_LUHN_CARD = "4111111111111112"  # 末位改动，Luhn 校验位不过；且 17 位超出 OTP 正则上限


class TestClassify(unittest.TestCase):
    # ———— OTP：裸数字 / 带分隔，含本次修复的边界 ————
    def test_bare_four_digit_otp_is_classified(self):
        """回归测试：修复前 classify('1234') 返回 None（见文件头 bug 说明）。"""
        self.assertEqual(CP.classify("1234"), "otp")

    def test_bare_three_digit_is_below_minimum_and_not_otp(self):
        self.assertIsNone(CP.classify("123"))

    def test_delimited_four_digit_otp_is_classified(self):
        self.assertEqual(CP.classify("12 34"), "otp")
        self.assertEqual(CP.classify("1-234"), "otp")

    def test_bare_eight_digit_otp_is_classified(self):
        self.assertEqual(CP.classify("12345678"), "otp")

    def test_nine_or_more_bare_digits_exceeds_otp_range_and_is_not_classified(self):
        # 9 位裸数字：OTP 正则能匹配，但抽出的位数超过 4-8 位门槛，也够不上卡号（<13 位），应为 None。
        self.assertIsNone(CP.classify("123456789"))

    def test_empty_or_whitespace_text_returns_none(self):
        self.assertIsNone(CP.classify(""))
        self.assertIsNone(CP.classify("   "))

    def test_clean_text_returns_none(self):
        self.assertIsNone(CP.classify("just a normal clipboard note"))

    # ———— 银行卡：过 / 不过 Luhn ————
    def test_luhn_valid_card_is_classified_as_card(self):
        self.assertEqual(CP.classify(VALID_CARD), "card")

    def test_luhn_invalid_card_is_not_classified(self):
        self.assertIsNone(CP.classify(INVALID_LUHN_CARD))

    # ———— 密钥 / token ————
    def test_known_secret_prefix_is_classified_as_secret(self):
        self.assertEqual(CP.classify("sk-abcdefghij1234567890"), "secret")

    def test_secret_key_value_pattern_is_classified_as_secret(self):
        self.assertEqual(CP.classify("password: hunter2xyz"), "secret")
        self.assertEqual(CP.classify("api_key=abcdEFGH123456"), "secret")


class TestConcealedType(unittest.TestCase):
    def test_case_insensitive_match(self):
        self.assertTrue(CP.is_concealed_type(["org.nspasteboard.ConcealedType"]))
        self.assertTrue(CP.is_concealed_type(["ORG.NSPASTEBOARD.TRANSIENTTYPE"]))

    def test_empty_or_none_is_false(self):
        self.assertFalse(CP.is_concealed_type(None))
        self.assertFalse(CP.is_concealed_type([]))

    def test_unrelated_types_are_false(self):
        self.assertFalse(CP.is_concealed_type(["public.utf8-plain-text"]))


class TestShouldSkip(unittest.TestCase):
    # ———— 系统标记（第一道防线）：默认排除，password 开关关闭则不再短路 ————
    def test_concealed_type_skipped_by_default_exclusions(self):
        skip, reason = CP.should_skip("anything", ["org.nspasteboard.ConcealedType"], {})
        self.assertTrue(skip)
        self.assertEqual(reason, "concealed")

    def test_concealed_type_with_password_exclusion_off_falls_through_to_content_check(self):
        skip, reason = CP.should_skip(
            "hello world", ["org.nspasteboard.ConcealedType"], {"password": False}
        )
        self.assertEqual((skip, reason), (False, ""))

    # ———— 内容启发式（第二道防线）：各类别独立开关生效 ————
    def test_otp_exclusion_toggle(self):
        self.assertEqual(CP.should_skip("123456", None, {"otp": True}), (True, "otp"))
        self.assertEqual(CP.should_skip("123456", None, {"otp": False}), (False, ""))

    def test_card_exclusion_toggle(self):
        self.assertEqual(CP.should_skip(VALID_CARD, None, {"card": True}), (True, "card"))
        self.assertEqual(CP.should_skip(VALID_CARD, None, {"card": False}), (False, ""))

    def test_secret_reason_maps_to_password_exclusion_key_not_secret(self):
        """_REASON_KEY 把 'secret' 映射到设置里的 'password' 开关（UI 只有 password/otp/card 三个
        开关，没有独立的 secret 开关）——即便显式打开一个不存在的 'secret' 键也不生效，
        必须靠 'password' 键控制。"""
        skip, reason = CP.should_skip(
            "sk-abcdefghij1234567890", None, {"password": False, "secret": True}
        )
        self.assertEqual((skip, reason), (False, ""))
        skip2, reason2 = CP.should_skip("sk-abcdefghij1234567890", None, {"password": True})
        self.assertEqual((skip2, reason2), (True, "secret"))

    def test_exclusions_default_to_all_true_when_missing_or_none(self):
        self.assertEqual(CP.should_skip("123456", None, None), (True, "otp"))
        self.assertEqual(CP.should_skip("123456", None, {}), (True, "otp"))

    def test_clean_text_is_never_skipped(self):
        self.assertEqual(
            CP.should_skip("just a normal clipboard note", None, {}), (False, "")
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
