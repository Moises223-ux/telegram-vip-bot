import unittest

from pix import build_pix_payload, crc16_ccitt, sanitize_txid


class PixPayloadTests(unittest.TestCase):
    def test_crc16_known_vector(self) -> None:
        self.assertEqual(crc16_ccitt("123456789"), "29B1")

    def test_payload_structure_and_crc(self) -> None:
        payload = build_pix_payload(
            key="chave@exemplo.com",
            name="José da Silva",
            city="São Paulo",
            amount_cents=2990,
            txid="PIX-AB12",
        )
        self.assertTrue(payload.startswith("000201"))
        self.assertIn("0014br.gov.bcb.pix01" + "17chave@exemplo.com", payload)
        self.assertIn("540529.90", payload)
        self.assertIn("5802BR", payload)
        self.assertIn("5913JOSE DA SILVA", payload)
        self.assertIn("6009SAO PAULO", payload)
        self.assertIn("62110507PIXAB12", payload)
        body, crc = payload[:-4], payload[-4:]
        self.assertTrue(body.endswith("6304"))
        self.assertEqual(crc, crc16_ccitt(body))

    def test_payload_without_amount(self) -> None:
        payload = build_pix_payload(key="12345678900", name="Loja", city="Rio", txid="***")
        fields = parse_tlv(payload[:-4])
        self.assertNotIn("54", fields)
        self.assertEqual(fields["53"], "986")
        self.assertEqual(fields["62"], "0503***")
        self.assertEqual(payload[-4:], crc16_ccitt(payload[:-4]))

    def test_invalid_amount(self) -> None:
        with self.assertRaises(ValueError):
            build_pix_payload(key="a", name="b", city="c", amount_cents=0)

    def test_empty_key(self) -> None:
        with self.assertRaises(ValueError):
            build_pix_payload(key="  ", name="b", city="c")

    def test_sanitize_txid(self) -> None:
        self.assertEqual(sanitize_txid("PIX-AB12"), "PIXAB12")
        self.assertEqual(sanitize_txid("***"), "***")
        self.assertEqual(sanitize_txid("a" * 40), "A" * 25)


def parse_tlv(data: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    i = 0
    while i < len(data):
        field_id = data[i : i + 2]
        length = int(data[i + 2 : i + 4])
        fields[field_id] = data[i + 4 : i + 4 + length]
        i += 4 + length
    return fields


if __name__ == "__main__":
    unittest.main()
