#!/usr/bin/env python3
"""
Main test suite for the Hipocrate API
"""
import asyncio
import aiohttp
import os
import argparse
import sys
import unittest

# Import test functions from separate modules
from tests.root import test_root_endpoint
from tests.auth import test_basic_auth_success, test_basic_auth_missing_credentials, test_basic_auth_invalid_credentials
from tests.patients import test_patient_search_endpoint, test_invalid_patient_search, test_patient_endpoint_missing_id
from tests.analyses import test_observations_endpoint_missing_patient_id
from tests.reports import test_diagnostic_report_endpoint_missing_id
from tests.checkout import test_encounter_endpoint_missing_id, test_encounter_endpoint_known_id
from tests.checkin import test_checkin_endpoint_missing_id, test_checkin_endpoint_known_id
from tests.checkup import test_checkup_endpoint_missing_id, test_checkup_endpoint_known_id
from tests.cnp import test_cnp_validation_endpoint, test_cnp_validation_missing_id
from tests.worklist import (TestNameToDicom, TestBuildDatasets,
                             TestWorklistCache, TestWorklistSCP, TestLoadConfig)
from tests.pacs import (TestLoadConfig as TestPacsLoadConfig, TestCnpPreFilter,
                         TestBuildIdentifier, TestClassify, TestStatusFor,
                         TestDicomDatetime, TestStudiesForDay)
from tests.matching import (TestMatch, TestAssign, TestStore as TestMatchStore,
                             TestParameters as TestMatchParameters, TestNarrowByDt)
from tests.extractors import test_extract_text_after_label_basic, test_extract_text_after_label_with_element_tag, test_extract_text_after_label_with_stop_at, test_extract_text_after_label_not_found, test_extract_text_after_label_case_insensitive, test_extract_text_with_bold_tag, test_extract_text_with_bold_and_underline_tags, test_extract_text_with_whitespace, test_extract_id_from_link_basic, test_extract_id_from_link_with_custom_pattern, test_extract_id_from_link_no_href, test_extract_id_from_link_no_match, test_extract_ids_from_links_basic, test_extract_ids_from_links_with_custom_pattern, test_extract_ids_from_links_no_matches
from tests.hipo_data import TestHippoData
from tests.events import TestEventBus
from tests.llm_client import TestProviderSelection, TestPromptRegistry
from tests.regions import TestLoadRegionRules
from tests.snippets import TestLoadSnippets, TestUserSnippets
from tests.fontawesome import TestFontAwesomeSubset
from tests.config import TestHippobridgeLoadConfig, TestInitLlm, TestGitignoreOnlyTracksExamples
from tests.hippoclient_parsing import (TestParseBuletinHeader, TestIsMeaningfulText,
                                       TestSolicitareEmptyForm, TestCerereRecentStrip,
                                       TestSolicitareDerivedFields, TestDiagnosticReportFlags,
                                       TestSolicitareDates)
from tests.hippoclient_write import (
    TestReportWriteErrors, TestReportValidateErrors, TestCererePerformErrors,
    TestWebJsonResponseEndToEnd, TestTextToReportHtml, TestMainPageBounce,
)
from tests.hippoclient_reauth import TestDeadSessionRelogin
from tests.hippoclient_triage import TestTriageResolution
from tests.hippoclient_schedule import TestWardFamily, TestApplyFiltersSection, TestTranslation, TestFhirBundle
from tests.queuestats import (TestParsing as TestQueueParsing, TestJobs as TestQueueJobs,
                              TestStats as TestQueueStats, TestCompute as TestQueueCompute,
                              TestOnCallShift as TestQueueOnCallShift)
from tests.strain import (TestClock as TestStrainClock, TestAccumulated as TestStrainAccumulated,
                          TestNow as TestStrainNow, TestBurst as TestStrainBurst,
                          TestIndex as TestStrainIndex)
from tests.hippobridge_handlers import TestServeSpec, TestGetCacheStats, TestBackfillSearch, TestEncounterSummary, TestScheduleQueueGlue
from tests.search import TestSearchIndex
from tests.upu_us_stats import (TestShiftOf, TestParse, TestStats as TestUpuStats,
    TestIntervals, TestOutcome, TestStudy, TestEndToEnd as TestUpuEndToEnd)
from tests.control import TestScore as TestControlScore
from tests.recurring import TestRecurring
from tests.appropriateness import TestGuide, TestAssess, TestRealGuide, TestRowCache
from tests.upu_called import (TestPickPresentation, TestNames as TestCalledNames,
    TestFeatures as TestCalledFeatures, TestTexts as TestCalledTexts, TestRoster as TestCalledRoster)
from tests.sqlcache import (
    TestRoute, TestSqliteCacheRoundTrip, TestIterEntries, TestCleanup,
    TestStats, TestConcurrency, TestAiCache,
)

# Configuration
BASE_URL = "http://localhost:44660"
HYP_USER = os.getenv("HYP_USER")
HYP_PASS = os.getenv("HYP_PASS")

# Group tests by functionality
TEST_GROUPS = {
    "all": [
        test_root_endpoint,
        test_basic_auth_success,
        test_basic_auth_missing_credentials,
        test_basic_auth_invalid_credentials,
        test_patient_search_endpoint,
        test_invalid_patient_search,
        test_patient_endpoint_missing_id,
        test_observations_endpoint_missing_patient_id,
        test_diagnostic_report_endpoint_missing_id,
        test_encounter_endpoint_missing_id,
        test_encounter_endpoint_known_id,
        test_checkin_endpoint_missing_id,
        test_checkin_endpoint_known_id,
        test_checkup_endpoint_missing_id,
        test_checkup_endpoint_known_id,
        test_cnp_validation_endpoint,
        test_cnp_validation_missing_id,
        test_extract_text_after_label_basic,
        test_extract_text_after_label_with_element_tag,
        test_extract_text_after_label_with_stop_at,
        test_extract_text_after_label_not_found,
        test_extract_text_after_label_case_insensitive,
        TestHippoData,
        TestEventBus,
        TestProviderSelection,
        TestPromptRegistry,
        TestLoadRegionRules,
        TestLoadSnippets, TestUserSnippets,
        TestHippobridgeLoadConfig,
        TestInitLlm,
        TestGitignoreOnlyTracksExamples,
        TestParseBuletinHeader,
        TestReportWriteErrors,
        TestReportValidateErrors,
        TestCererePerformErrors,
        TestWebJsonResponseEndToEnd,
        TestTextToReportHtml,
        TestTriageResolution,
        TestServeSpec,
        TestGetCacheStats,
        TestBackfillSearch,
        TestSearchIndex,
        TestShiftOf, TestParse, TestUpuStats, TestIntervals, TestOutcome, TestStudy, TestUpuEndToEnd,
        TestRoute, TestSqliteCacheRoundTrip, TestIterEntries, TestCleanup,
        TestStats, TestConcurrency, TestAiCache,
        TestQueueParsing, TestQueueJobs, TestQueueStats, TestQueueCompute, TestQueueOnCallShift,
        TestMatch, TestAssign, TestMatchStore, TestMatchParameters, TestNarrowByDt,
    ],
    "root": [test_root_endpoint],
    "auth": [
        test_basic_auth_success,
        test_basic_auth_missing_credentials,
        test_basic_auth_invalid_credentials
    ],
    "patients": [
        test_patient_search_endpoint,
        test_invalid_patient_search,
        test_patient_endpoint_missing_id
    ],
    "analyses": [test_observations_endpoint_missing_patient_id],
    "reports": [test_diagnostic_report_endpoint_missing_id],
    "checkout": [test_encounter_endpoint_missing_id, test_encounter_endpoint_known_id],
    "checkin": [test_checkin_endpoint_missing_id, test_checkin_endpoint_known_id],
    "checkup": [test_checkup_endpoint_missing_id, test_checkup_endpoint_known_id],
    "cnp": [
        test_cnp_validation_endpoint,
        test_cnp_validation_missing_id
    ],
    "extractors": [
        test_extract_text_after_label_basic,
        test_extract_text_after_label_with_element_tag,
        test_extract_text_after_label_with_stop_at,
        test_extract_text_after_label_not_found,
        test_extract_text_after_label_case_insensitive,
        test_extract_text_with_bold_tag,
        test_extract_text_with_bold_and_underline_tags,
        test_extract_text_with_whitespace,
        test_extract_id_from_link_basic,
        test_extract_id_from_link_with_custom_pattern,
        test_extract_id_from_link_no_href,
        test_extract_id_from_link_no_match,
        test_extract_ids_from_links_basic,
        test_extract_ids_from_links_with_custom_pattern,
        test_extract_ids_from_links_no_matches
    ],
    "hippodata": [TestHippoData],
    "events": [TestEventBus],
    "worklist": [TestNameToDicom, TestBuildDatasets, TestWorklistCache, TestWorklistSCP, TestLoadConfig],
    "pacs": [TestPacsLoadConfig, TestCnpPreFilter, TestBuildIdentifier, TestClassify, TestStatusFor,
             TestDicomDatetime, TestStudiesForDay],
    "matching": [TestMatch, TestAssign, TestMatchStore, TestMatchParameters, TestNarrowByDt],
    "llm": [
        TestProviderSelection,
        TestPromptRegistry,
    ],
    "regions": [TestLoadRegionRules],
    "snippets": [TestLoadSnippets, TestUserSnippets],
    "fontawesome": [TestFontAwesomeSubset],
    "config": [TestHippobridgeLoadConfig, TestInitLlm, TestGitignoreOnlyTracksExamples],
    "hippoclient_parsing": [TestParseBuletinHeader, TestIsMeaningfulText,
                            TestSolicitareEmptyForm, TestCerereRecentStrip,
                            TestSolicitareDerivedFields, TestDiagnosticReportFlags,
                            TestSolicitareDates],
    "hippoclient_reauth": [TestDeadSessionRelogin],
    "hippoclient_write": [
        TestReportWriteErrors, TestReportValidateErrors, TestCererePerformErrors,
        TestWebJsonResponseEndToEnd, TestTextToReportHtml, TestMainPageBounce,
    ],
    "hippoclient_triage": [TestTriageResolution],
    "hippoclient_schedule": [TestWardFamily, TestApplyFiltersSection, TestTranslation, TestFhirBundle],
    "queuestats": [TestQueueParsing, TestQueueJobs, TestQueueStats, TestQueueCompute, TestQueueOnCallShift],
    "strain": [TestStrainClock, TestStrainAccumulated, TestStrainNow, TestStrainBurst, TestStrainIndex],
    "hippobridge_handlers": [TestServeSpec, TestGetCacheStats, TestBackfillSearch, TestEncounterSummary, TestScheduleQueueGlue],
    "search": [TestSearchIndex],
    "upu_us_stats": [TestShiftOf, TestParse, TestUpuStats, TestIntervals, TestOutcome, TestStudy, TestUpuEndToEnd],
    "control": [TestControlScore],
    "recurring": [TestRecurring],
    "appropriateness": [TestGuide, TestAssess, TestRealGuide, TestRowCache],
    "upu_called": [TestPickPresentation, TestCalledNames, TestCalledFeatures, TestCalledTexts, TestCalledRoster],
    "sqlcache": [
        TestRoute, TestSqliteCacheRoundTrip, TestIterEntries, TestCleanup,
        TestStats, TestConcurrency, TestAiCache,
    ],
}

async def run_tests(test_list) -> None:
    """Run specified API tests"""
    print(f"Starting API tests against {BASE_URL}")
    print("=" * 50)
    
    async with aiohttp.ClientSession() as session:
        results = []
        for test in test_list:
            try:
                from io import StringIO
                # Check for unittest.TestCase subclass first (classes are also callable)
                if isinstance(test, type) and issubclass(test, unittest.TestCase):
                    suite = unittest.TestLoader().loadTestsFromTestCase(test)
                    test_output = StringIO()
                    runner = unittest.TextTestRunner(stream=test_output, verbosity=2)
                    test_result = runner.run(suite)
                    success = test_result.wasSuccessful()
                    results.append(success)
                    test_name = test.__name__
                    print(f"Test {test_name}: {'PASS' if success else 'FAIL'}")
                    if not success:
                        print(test_output.getvalue())
                else:
                    # Regular async test function
                    result = await test(session)
                    results.append(result)
            except Exception as e:
                # Safely get test name for error reporting
                test_name = getattr(test, '__name__', str(test))
                print(f"Test {test_name} failed with exception: {e}")
                results.append(False)
            print()
        
        # Summary
        passed = sum(results)
        total = len(results)
        print("=" * 50)
        print(f"Test Results: {passed}/{total} tests passed")
        
        if passed == total:
            print("All tests passed! 🎉")
        else:
            print(f"{total - passed} tests failed. ❌")

def main():
    parser = argparse.ArgumentParser(description="Run Hipocrate API tests")
    parser.add_argument(
        "test_group", 
        nargs="?", 
        default="all",
        choices=list(TEST_GROUPS.keys()),
        help="Test group to run (default: all)"
    )
    
    args = parser.parse_args()
    
    if args.test_group not in TEST_GROUPS:
        print(f"Error: Unknown test group '{args.test_group}'")
        print(f"Available groups: {', '.join(TEST_GROUPS.keys())}")
        sys.exit(1)
    
    test_list = TEST_GROUPS[args.test_group]
    print(f"Running {args.test_group} tests ({len(test_list)} tests)")
    
    asyncio.run(run_tests(test_list))

if __name__ == "__main__":
    main()
