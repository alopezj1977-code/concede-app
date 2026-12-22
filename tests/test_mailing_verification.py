from mailing_verification import verify_email_list


def test_verifies_syntax_duplicate_and_mx_without_smtp():
    result = verify_email_list(
        ["ana@example.com", "bad-address", "dup@example.com", "dup@example.com", "nomx@sin-mx.example"],
        resolver=lambda domain: ["mx.example"] if domain == "example.com" else [],
    )
    assert result[0]["result"] == "VALIDO"
    assert result[1]["reason"] == "SINTAXIS"
    assert result[2]["reason"] == "DUPLICADO"
    assert result[3]["reason"] == "DUPLICADO"
    assert result[4]["reason"] == "SIN_MX"


def test_dns_failure_is_not_verified():
    result = verify_email_list(["ana@example.com"], resolver=lambda domain: [])
    assert result[0]["result"] == "INVALIDO"
