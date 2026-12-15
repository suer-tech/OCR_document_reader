import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from ocr_platform.services.extraction_agent import (
    run_agent_extraction,
    ClaimsAmountResult,
    CreditorResult,
    CreditorInnResult,
    CompanyNameResult,
    CompanyComparisonResult,
)
from ocr_platform.services import extraction_agent


MINIMAL_PROFILE = {
    "models": {
        "llm_extraction": {
            "provider": "opencode",
            "model": "test-model",
        }
    }
}


class MockPart:
    def __init__(self, tool_name):
        self.tool_name = tool_name

class MockMessage:
    def __init__(self, parts):
        self.parts = parts

def make_mock_result(data, tool_called=True):
    mock_res = MagicMock()
    mock_res.data = data
    if tool_called:
        mock_res.all_messages.return_value = [MockMessage([MockPart("search_creditor_name")])]
    else:
        mock_res.all_messages.return_value = []
    return mock_res

@pytest.mark.asyncio
async def test_claims_amount_calculation_in_code():
    # Test multiple commitments: sums all amounts
    mock_run = AsyncMock()
    mock_run.return_value = make_mock_result(ClaimsAmountResult(
        commitments_count=2,
        amounts=[150000.50, 75000.25],
        confidence=0.9,
        reasoning="Найдено 2 кредитных договора"
    ))

    with patch.object(extraction_agent.agent_claims_amount, 'run', mock_run):
        fields_config = {
            "claims_amount": {
                "extraction_method": "llm_claims_amount",
                "prompt_instruction": "Extract sums"
            }
        }
        res = await run_agent_extraction("test text", fields_config, profile_config=MINIMAL_PROFILE)
        assert res["claims_amount"]["value"] == "225000.75"  # 150000.50 + 75000.25

    # Test single commitment: returns the single amount
    mock_run.return_value = make_mock_result(ClaimsAmountResult(
        commitments_count=1,
        amounts=[150000.50],
        confidence=0.9,
        reasoning="Найдено 1 обязательство"
    ))
    with patch.object(extraction_agent.agent_claims_amount, 'run', mock_run):
        res = await run_agent_extraction("test text", fields_config, profile_config=MINIMAL_PROFILE)
        assert res["claims_amount"]["value"] == "150000.50"

    # Test invalid format (null fields) returns None
    mock_run.return_value = make_mock_result(ClaimsAmountResult(
        commitments_count=None,
        amounts=None,
        confidence=0.0,
        reasoning="Не удалось определить"
    ))
    with patch.object(extraction_agent.agent_claims_amount, 'run', mock_run):
        res = await run_agent_extraction("test text", fields_config, profile_config=MINIMAL_PROFILE)
        assert res["claims_amount"]["value"] is None


@pytest.mark.asyncio
async def test_creditor_format_validation_and_retry():
    mock_run = AsyncMock()
    # 1st attempt: raise ValueError to simulate validation exception
    # 2nd attempt: return valid CreditorResult
    mock_run.side_effect = [
        ValueError("Invalid structure format from LLM"),
        make_mock_result(CreditorResult(
            creditor_name="ООО Ромашка",
            creditor_name_web=None,
            creditor_final="ООО Ромашка",
            confidence=0.9,
            reasoning="second attempt"
        ))
    ]

    with patch.object(extraction_agent.agent_creditor, 'run', mock_run):
        fields_config = {
            "creditor": {
                "required": True,
                "extraction_method": "llm",
                "prompt_instruction": "Extract creditor"
            }
        }
        res = await run_agent_extraction("test text", fields_config, profile_config=MINIMAL_PROFILE)
        
        # Check that it extracted the creditor name from the second attempt
        assert res["creditor"]["value"] == "ООО Ромашка"
        assert res["creditor"]["confidence"] == 0.9
        assert mock_run.call_count == 2


@pytest.mark.asyncio
async def test_creditor_verification_by_inn():
    # Setup fields config with both creditor_inn and creditor
    fields_config = {
        "creditor": {
            "extraction_method": "llm",
            "prompt_instruction": "Extract creditor"
        },
        "creditor_inn": {
            "extraction_method": "llm_with_tools",
            "prompt_instruction": "Extract INN"
        }
    }

    # Mock creditor_inn extraction to return INN 7730233723
    # Mock creditor extraction to return "ООО Ромашка"
    mock_agent_run = AsyncMock()
    mock_agent_run.side_effect = [
        make_mock_result(CreditorInnResult(INN="7730233723", confidence=0.95, reasoning="inn found")),
        make_mock_result(CreditorResult(
            creditor_name="ООО Ромашка",
            creditor_name_web=None,
            creditor_final="ООО Ромашка",
            confidence=0.9,
            reasoning="extracted creditor"
        )),
    ]

    mock_search = patch("ocr_platform.services.extraction_agent._search_by_inn", return_value="Registry Info: ООО Ромашка, ИНН 7730233723")
    mock_web_name_run = AsyncMock()
    mock_web_name_run.return_value = make_mock_result(CompanyNameResult(company_name="ООО Ромашка", reasoning="Found name"))
    mock_comp_run = AsyncMock()
    mock_comp_run.return_value = make_mock_result(CompanyComparisonResult(
        is_same=True,
        difference_type="exact",
        reasoning="Exactly identical"
    ))

    with patch.object(extraction_agent.agent_creditor_inn, 'run', mock_agent_run), \
         patch.object(extraction_agent.agent_creditor, 'run', mock_agent_run), \
         mock_search, \
         patch.object(extraction_agent.company_name_extraction_agent, 'run', mock_web_name_run), \
         patch.object(extraction_agent.company_comparison_agent, 'run', mock_comp_run):
         
        res = await run_agent_extraction("test text", fields_config, profile_config=MINIMAL_PROFILE)
        assert res["creditor_inn"]["value"] == "7730233723"
        assert res["creditor"]["value"] == "ООО Ромашка"
        assert res["creditor"]["confidence"] == 0.9

    # Test minor mismatch -> corrects name and confidence to 0.5
    mock_agent_run.side_effect = [
        make_mock_result(CreditorInnResult(INN="7730233723", confidence=0.95, reasoning="inn found")),
        make_mock_result(CreditorResult(
            creditor_name="ООО Ромашк",
            creditor_name_web=None,
            creditor_final="ООО Ромашк",
            confidence=0.9,
            reasoning="typo in ocr"
        )),
    ]
    mock_web_name_run.return_value = make_mock_result(CompanyNameResult(company_name="ООО Ромашка", reasoning="Registry name"))
    mock_comp_run.return_value = make_mock_result(CompanyComparisonResult(
        is_same=True,
        difference_type="minor",
        reasoning="Minor OCR typo"
    ))

    with patch.object(extraction_agent.agent_creditor_inn, 'run', mock_agent_run), \
         patch.object(extraction_agent.agent_creditor, 'run', mock_agent_run), \
         mock_search, \
         patch.object(extraction_agent.company_name_extraction_agent, 'run', mock_web_name_run), \
         patch.object(extraction_agent.company_comparison_agent, 'run', mock_comp_run):
         
        res = await run_agent_extraction("test text", fields_config, profile_config=MINIMAL_PROFILE)
        assert res["creditor"]["value"] == "ООО Ромашка"
        assert res["creditor"]["confidence"] == 0.5

    # Test critical mismatch -> retries 3 times, returns "Ошибка распознавания"
    mock_agent_run.side_effect = [
        make_mock_result(CreditorInnResult(INN="7730233723", confidence=0.95, reasoning="inn found")),
        make_mock_result(CreditorResult(
            creditor_name="ПАО Сбербанк",
            creditor_name_web=None,
            creditor_final="ПАО Сбербанк",
            confidence=0.9,
            reasoning="critical error in ocr"
        )),
        make_mock_result(CreditorResult(
            creditor_name="ПАО Сбербанк",
            creditor_name_web=None,
            creditor_final="ПАО Сбербанк",
            confidence=0.9,
            reasoning="critical error in ocr"
        )),
        make_mock_result(CreditorResult(
            creditor_name="ПАО Сбербанк",
            creditor_name_web=None,
            creditor_final="ПАО Сбербанк",
            confidence=0.9,
            reasoning="critical error in ocr"
        )),
    ]
    mock_web_name_run.return_value = make_mock_result(CompanyNameResult(company_name="ООО Ромашка", reasoning="Registry name"))
    mock_comp_run.return_value = make_mock_result(CompanyComparisonResult(
        is_same=False,
        difference_type="critical",
        reasoning="Completely different entities"
    ))

    with patch.object(extraction_agent.agent_creditor_inn, 'run', mock_agent_run), \
         patch.object(extraction_agent.agent_creditor, 'run', mock_agent_run), \
         mock_search, \
         patch.object(extraction_agent.company_name_extraction_agent, 'run', mock_web_name_run), \
         patch.object(extraction_agent.company_comparison_agent, 'run', mock_comp_run):
         
        res = await run_agent_extraction("test text", fields_config, profile_config=MINIMAL_PROFILE)
        assert res["creditor"]["value"] == "Ошибка распознавания"
        assert res["creditor"]["confidence"] == 0.0


@pytest.mark.asyncio
async def test_rtk_individual_fallback_checks_document_before_registry(monkeypatch):
    fields = {"creditor": {"extraction_method": "llm"}, "creditor_inn": {"extraction_method": "llm"}}
    header = MagicMock(creditor_header="ООО Ромашка", confidence=0.8, reasoning="шапка")
    run = AsyncMock(return_value=make_mock_result(header))
    lookup = MagicMock(return_value=[{"value": "ООО Чужая", "data": {
        "type": "LEGAL", "branch_type": "MAIN", "inn": "7707083893",
    }}])
    monkeypatch.setattr(extraction_agent.agent_rtk_header, "run", run)
    monkeypatch.setattr("ocr_platform.services.rtk_identity.dadata_party_suggestions", lookup)
    result = await run_agent_extraction(
        "Кредитор: ООО Ромашка ИНН 7707083893", fields, profile_id="rtk", profile_config=MINIMAL_PROFILE
    )
    assert result["creditor"]["value"] == "ООО Ромашка"
    assert result["creditor_inn"]["confidence"] == 0.2
    assert result["creditor_inn"]["validation_issue"]
    lookup.assert_called_once_with("7707083893", by_inn=True)


@pytest.mark.asyncio
async def test_rtk_combined_extraction():
    fields_config = {
        "creditor": {
            "extraction_method": "llm_with_tools",
            "prompt_instruction": "Extract creditor",
        },
        "creditor_inn": {
            "extraction_method": "llm_with_tools",
            "prompt_instruction": "Extract INN",
        },
        "claims_amount": {
            "extraction_method": "llm_claims_amount",
            "prompt_instruction": "Extract sums",
        },
        "grounds": {
            "extraction_method": "llm",
            "prompt_instruction": 'Extract grounds, VALID_GROUNDS: - "кредитный договор"',
        },
    }

    from ocr_platform.services.extraction_agent import RtkCombinedResult

    mock_combined_run = AsyncMock(
        return_value=make_mock_result(
            RtkCombinedResult(
                creditor_header="ООО Ромашка",
                creditor_header_confidence=0.93,
                creditor_header_reasoning="шапка",
                creditor_inn="7730233723",
                creditor_inn_confidence=0.95,
                creditor_inn_reasoning="inn found in combined",
                commitments_count=2,
                amounts=[100000.0, 50000.0],
                claims_amount_confidence=0.9,
                claims_amount_reasoning="sums found",
                grounds="кредитный договор",
                grounds_confidence=0.95,
                grounds_reasoning="credit grounds",
                has_text_distortions=False,
            )
        )
    )

    lookup = MagicMock(return_value=[{"value": "ООО Ромашка", "data": {
        "type": "LEGAL", "branch_type": "MAIN", "inn": "7730233723",
    }}])
    with patch.object(extraction_agent.agent_rtk_combined, "run", mock_combined_run), \
         patch("ocr_platform.services.rtk_identity.dadata_party_suggestions", lookup):
        res = await run_agent_extraction(
            "Кредитор: ООО Ромашка ИНН 7730233723", fields_config, profile_id="rtk", profile_config=MINIMAL_PROFILE
        )

    assert res["creditor_inn"]["value"] == "7730233723"
    assert res["creditor_inn"]["source"] == "rtk_registry_verified"
    assert res["claims_amount"]["value"] == "150000.00"
    assert res["grounds"]["value"] == "кредитный договор"
    assert res["creditor"]["value"] == "ООО Ромашка"
    mock_combined_run.assert_awaited_once()
    lookup.assert_called_once_with("7730233723", by_inn=True)
