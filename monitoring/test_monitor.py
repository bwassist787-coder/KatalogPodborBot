import unittest

from monitoring.monitor import inn_quality, interpret, classify_simple


class MonitorContractTests(unittest.TestCase):
    def test_inn_quality(self):
        self.assertEqual(inn_quality("7707083893"), "Корректный")
        self.assertEqual(inn_quality("7707083894"), "Ошибочная контрольная сумма")
        self.assertEqual(inn_quality(""), "Не указан")
        self.assertEqual(inn_quality("3,85E+11"), "Ошибочный формат")

    def test_active_is_not_zsk_green(self):
        data = {"suggestions": [
            {"data": {"inn": "7707083893", "state": {"status": "ACTIVE"}}}
        ]}
        status, risk = interpret(data, "7707083893")
        self.assertEqual(status, "Действует")
        self.assertIn("не проверены", risk)
        self.assertNotIn("Зелёный", risk)

    def test_never_uses_another_company(self):
        data = {"suggestions": [
            {"data": {"inn": "9900000000", "state": {"status": "ACTIVE"}}}
        ]}
        status, risk = interpret(data, "7707083893")
        self.assertEqual(status, "Не найдено")

    def test_liquidated_is_risky(self):
        data = {"suggestions": [
            {"data": {"inn": "7707083893", "state": {"status": "LIQUIDATED"}}}
        ]}
        status, risk = interpret(data, "7707083893")
        self.assertEqual(status, "Ликвидирована")
        self.assertIn("Ликвидирована", risk)

    def test_unknown_status_fails_closed(self):
        data = {"suggestions": [
            {"data": {"inn": "7707083893", "state": {"status": "UNKNOWN"}}}
        ]}
        status, risk = interpret(data, "7707083893")
        self.assertEqual(status, "Нужна проверка")
        self.assertNotEqual(status, "Действует")

    def test_compact_classification_risk_first(self):
        self.assertEqual(classify_simple("Корректный", "Банкротство",
                                         "Юридический статус: Банкротство")[0],
                         "КРИТИЧНО")
        self.assertEqual(classify_simple("Корректный", "Ликвидация",
                                         "Юридический статус: Ликвидация")[0],
                         "РИСК")
        self.assertEqual(classify_simple("Корректный", "Действует",
                                         "Иные риски, включая ЗСК, не проверены")[0],
                         "ДЕЙСТВУЕТ")

    def test_invalid_inn_never_appears_valid(self):
        status, reason = classify_simple("Ошибочный формат", "Действует", "")
        self.assertEqual(status, "ОШИБКА ИНН")
        self.assertIn("ИНН", reason)

    def test_uncertain_company_never_auto_approved(self):
        self.assertEqual(classify_simple("Корректный", "Не найдено",
                                         "Нет точного совпадения ИНН")[0],
                         "ПРОВЕРИТЬ")


if __name__ == "__main__":
    unittest.main()
