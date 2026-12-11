"""Verified migration digests from the 50-, 61- and 64-migration deployments.

Keys are SHA-256 of the original SQL with LF endings. LEGACY_CRLF permits
only those scripts whose full CRLF representation actually shipped. The mixed
endings on other deployments require an exact old digest for that LF content.
The signed TUI wheel and the two business database ledgers agree with these
original byte variants. Existing database records retain their original hashes.
"""

LEGACY_CRLF = {
    "df71d4ac1b3af21412142021a73599c032394faa1b88b5289ce6f8ad215af6de",  # 0001_runtime_core
    "541ebbd98ef71c9bc37e695a14f84af1f7d5ddb4bddb3ccb5dd5dba6e2d0d565",  # 0002_contract_execution
    "93dfaf7e250a21b93573675655dce6b217571893a48c4389174fd2de0f8049ee",  # 0003_notification_contract
    "7689667c2d8c236b0f5bb787a5a1f434927d1831e2d7768d1c62428bc74fbfcf",  # 0004_credential_metadata
    "b2d3b1c5fc85712b493ac87f003e6ba6edd530ccdb888f0bb7d2ebb91a585738",  # 0005_harness_state
    "b1ad92107963f986dee0a89c0d6b799be3837545a4787dac1ed4c50edfe3f933",  # 0006_conversation_gateway
    "9ce1189ea7ee013af780e0cd4a21b0ec3c0921998b57f1dbf0f956c2f560d473",  # 0007_wecom_delivery
    "0354364a3d082bfa28f033988f7c4108aac9386f05a899783fe1661e165607ce",  # 0008_wecom_notification
    "474aaa864d2dfb817e1364aedf435ace88d6c661c00f7ef2c7c0d2da6900724c",  # 0009_long_term_memory
    "42bcef51e3701adc83017f00363b144f25bb40aa183c1e62b7f880cadbce1c4e",  # 0010_personal_tasks
    "e97333ebfed2145551dcb78e2c477a105add1efdaa1f7f5cc8b965356738d754",  # 0011_approval_requests
    "449a647aee5e713c21a74a2f55ee3a8c4c29ab68a22de6e4c2ba3eb16a3dd334",  # 0012_personal_goals
    "3eafd57a0c345ce9a110375f5865257aa5137b877ac383de4aef43a6414af7a2",  # 0013_goal_tasks_evidence
    "1ff732659a5a4145d69fba0d9a8732a9e558de342843b354f9efb82d02558fce",  # 0014_goal_reviews
    "fafa9152af575f4ecd6df5438276659fceb0edb20608147e30c6a45a83bf4c74",  # 0015_goal_review_schedule_request
    "478f66f02630570b1cab269cc6c15cabddb9df1cebe851cfd9df337dfd4a2510",  # 0016_goal_review_workflow
    "c0e658b1ae21cc6d4347b8a6d2c2794028933aa64123e70adf862240ff01ca3f",  # 0017_goal_progress
    "e2b6b40f5f21d7abc065fcd95d122524f6c6c5be43841578e8a2e76bf2eae01c",  # 0018_goal_personal_task_links
    "3aa39a9a24816dc861b02cdb0b0cb34b4a34cff86c8ca85b52da3bd0dd8b77e7",  # 0019_goal_evidence_resolution
    "cd94d506808d37a02c4e0849214b8b834642b051d58adc19d814da1c531f3da3",  # 0020_project_mode
    "e78dd8490f3ddfb889dadb7b00cd6173c1bb22ac4e9484dd09c63e5779654000",  # 0021_project_goals
    "624bd0044df1614ef889ed0fbb49a14f3a9bace408fb351b8e55107e9bc267ec",  # 0022_goal_notification_claims
    "2aa116bc161e4e22ae4ceada31b77f4917161d386c334d8d28c361c8d62dd8bc",  # 0023_ai_research_source_refs
    "cc26a0f40a247cb9270529fe1945e10339208088c5175f65e5f501e120bd1298",  # 0024_project_model_access
    "b9a5f4b0f2e2f1ee708da8fc0edfbbd11705a681f391b491f50861555a7ba5fb",  # 0025_goal_source_rechecks
    "1d0e5b1f30d78cec4a214d855242aa8669972d2a58da1901d010d51d1a271885",  # 0026_goal_evidence_disputes
    "7eb0db6acbb821ed87712886edbc0accbc20e3d3c981dfc1c22857be993881e3",  # 0027_agent_handoffs
    "0c1dbfda2f84419c4b7b8fbc22da9551ee286e0d313eecf0a667f1a0553c8aa8",  # 0028_agent_handoff_verification
    "40c523995b4f90b4c11b20b2d6b2f33032a375739c2d33fa01c7aff938c7755a",  # 0029_planner_fallback_access
    "eb4aec374aa61318e690db76548469d4b0c9633bcb248f37f2b16a2c87c2cab2",  # 0030_codex_executions
    "87c22bbbff0432d1efe6107b3283c82c09535ee89d759e4a8516d1e8ce8a9b78",  # 0031_project_memory_revisions
    "110bc3b0ee272a3ef58539a434fdbdf364be06dc00bb39b0190d3e2a1837646c",  # 0032_codex_receipt_metadata_repair
    "19e70393318fc18b2bb60abda2411b44d7d54c0a067330d6f90dd9ac99a15350",  # 0033_goal_task_dependencies
    "1e699388358f8e6e546b2dabbb1d0dc14c4ad51088155fb6666c03f51a8b9854",  # 0034_project_sensitivity
    "655536aec07b5a87d710419d177bbf9d079e4dbba0cdfc3f23e31418e1ef4ed4",  # 0035_goal_task_evidence_validity
    "ce5e450030e6f385e49af7b03aff947d213813ffba0840f955b027711b448770",  # 0036_completed_task_evidence_disputes
    "15bc53b509bfbf11c9ffeb14cc1c40b4582ae461a8ea2d78c46da011ff84e557",  # 0037_personal_response_model
    "f78f76b3b615b2c8e74b0e203d9d87357ad3c938d4655d68f113d03e026db20b",  # 0038_personal_planning_model
    "7b10266ef6f72b29b5b5974aa180b1749402d1270e780b9f62260d839813b33a",  # 0039_personal_primary_response_access
    "6ea4a98d14d5a2f9df3bcc457e1c4ec36914fecedc32fedbf329976b4a283df9",  # 0040_agent_artifacts
    "1b17d9c96cf7ceb898adbd9ac9a00c2b8268a56c1e55fbdd5ea2756d8b397d16",  # 0041_codex_execution_baselines
    "5c7ada105df5d9647f9f01522f8ad64b3cf02425726c0d35fdeb99b1e2b9e4e5",  # 0042_wecom_delivery_diagnostics
    "7f5a6b90201857b98b93161c712c6345321517e0fa4f2d9362fa04a160d28b2c",  # 0043_natural_control_approvals
    "7ccdf61e2f7df3e910e9e6077b4488c858456027e85ba4bfb7bafc1e60d07525",  # 0044_project_model_routes
    "acd66c359c36ce4f58d195c51d0fa7c9b5ad2d746ff6f238af78a22a21207ea3",  # 0045_project_model_alternates
    "13e42c9c1b7523b029994fd6138d0e275978b8c6442e32c88f926764e04dd15c",  # 0046_project_model_route_purpose
    "8f221dac576993ff8bdd9c80faaacbaad959cb54832d5f775c5f46d6a35eead0",  # 0047_agent_artifact_invalidations
    "5b84930bcc2e3c122878386b6d85b9ce309ca8734ce700dd5890925db9dc819c",  # 0053_goal_model_usage
    "6d1ac1ad75bbfed1cad5ac70519fbd7343783f472a73a4587cb9625c5c7d1dc9",  # 0054_project_context_entries
    "1ca42651a7c15440b0f7abd78ba424815b79365b65471fe7d537702666f7e403",  # 0055_project_file_sources
    "f2ab6005c9a14902305aea04ea34dde03d121bb6c6fdcba192edea2ee8ebfabc",  # 0056_project_development_plans
    "0c44ba72ef1ca87fe36ba2d0f2584791357f9e5272f9a3bee6aec1167e0e91e0",  # 0057_project_task_executions
    "c3e37e17b0b7ea5907bf411fa333d3a32bccdd5bd031ab77bfbe964cd13b89dc",  # 0058_project_task_model_budgets
    "04cf1fada7ca49255d5659e1d257ebfa8db7b642a7acbb4494769683c2cb63fb",  # 0063_tui_sessions
}

LEGACY_MIXED = {
    # 0012_personal_goals
    "449a647aee5e713c21a74a2f55ee3a8c4c29ab68a22de6e4c2ba3eb16a3dd334":
        "51d62681bab9da4ef85ae29a9a00c99b26b8869832327f3ee26d48e336831270",
    # 0013_goal_tasks_evidence
    "3eafd57a0c345ce9a110375f5865257aa5137b877ac383de4aef43a6414af7a2":
        "8d67c7fb052c680510753524267cdd9a26cf735af13ca9ed27f77670b98e9384",
    # 0014_goal_reviews
    "1ff732659a5a4145d69fba0d9a8732a9e558de342843b354f9efb82d02558fce":
        "ae63ebc8d56feca2c48b819788131badbe498437602bf257de9fb4562988e163",
    # 0017_goal_progress
    "c0e658b1ae21cc6d4347b8a6d2c2794028933aa64123e70adf862240ff01ca3f":
        "975d0dfc59b8da9f21c74f04f348c3ec49dd269df762a2ef9c0aa138ee30e499",
    # 0018_goal_personal_task_links
    "e2b6b40f5f21d7abc065fcd95d122524f6c6c5be43841578e8a2e76bf2eae01c":
        "f6a20285aefd2f0afc706233dffa32a26537754cdde2385b43c9000e979887f2",
    # 0019_goal_evidence_resolution
    "3aa39a9a24816dc861b02cdb0b0cb34b4a34cff86c8ca85b52da3bd0dd8b77e7":
        "c9c19a3761cc9b5619a5f3b54a71ff8fad95c4fab774a552a05291a990851ea1",
    # 0020_project_mode
    "cd94d506808d37a02c4e0849214b8b834642b051d58adc19d814da1c531f3da3":
        "4f2b976feb268b10f8fb7f88e20b4790caaa1d6785ac7546e0452108683f38eb",
    # 0021_project_goals
    "e78dd8490f3ddfb889dadb7b00cd6173c1bb22ac4e9484dd09c63e5779654000":
        "f46bfefb9d252cea7c83312da9393e5b214115e5ef19f9078202949a73d57282",
    # 0022_goal_notification_claims
    "624bd0044df1614ef889ed0fbb49a14f3a9bace408fb351b8e55107e9bc267ec":
        "a56479463de48e9173148c8701a781dc1f94d5ac728a71322a142772b9ee5e7c",
    # 0023_ai_research_source_refs
    "2aa116bc161e4e22ae4ceada31b77f4917161d386c334d8d28c361c8d62dd8bc":
        "f52f23df4ca509eac61c7f7bf69d858d93914112d1a26a4c7a846bd25040c3f5",
    # 0024_project_model_access
    "cc26a0f40a247cb9270529fe1945e10339208088c5175f65e5f501e120bd1298":
        "ca0492e0162dcaa33b8a956193cbb94b77c1dd8f69d85ff997c1273fbe0c5dcb",
    # 0025_goal_source_rechecks
    "b9a5f4b0f2e2f1ee708da8fc0edfbbd11705a681f391b491f50861555a7ba5fb":
        "d4285a4037c4c0cab3abc71c30270409210b56e6fcdad03acb3e81ced223376f",
    # 0026_goal_evidence_disputes
    "1d0e5b1f30d78cec4a214d855242aa8669972d2a58da1901d010d51d1a271885":
        "16dbef16f9546770a955bd8b0992532c095840096f3e7345982bbe223a00ba5b",
    # 0030_codex_executions
    "eb4aec374aa61318e690db76548469d4b0c9633bcb248f37f2b16a2c87c2cab2":
        "9d97a0268f7f3da8e8d9f621e45a0d968a26e8f909ef7aa814eb29335e4801f0",
    # 0033_goal_task_dependencies
    "19e70393318fc18b2bb60abda2411b44d7d54c0a067330d6f90dd9ac99a15350":
        "be6b699311a06406016e0bc53f698aef5e6421476ce4b580f683abd871e26e14",
    # 0034_project_sensitivity
    "1e699388358f8e6e546b2dabbb1d0dc14c4ad51088155fb6666c03f51a8b9854":
        "6afbe61abd9f198707e2fca22e037fa3a279da2463c0bf9dc05b4ef89a9be65b",
    # 0039_personal_primary_response_access
    "7b10266ef6f72b29b5b5974aa180b1749402d1270e780b9f62260d839813b33a":
        "06afe5e875a383db9e799307c32117eb44669ad2b661ad3aa2eb8778a59f1b54",
    # 0042_wecom_delivery_diagnostics
    "5c7ada105df5d9647f9f01522f8ad64b3cf02425726c0d35fdeb99b1e2b9e4e5":
        "b1dd8e40e39f67b8b87e3febc03ab1d7f6ab01e3c1861ad6c5b1d148a3e4d196",
    # 0044_project_model_routes
    "7ccdf61e2f7df3e910e9e6077b4488c858456027e85ba4bfb7bafc1e60d07525":
        "13c92980087a984f396f423acaa845af95ded6cdb991d5a202312f5df95beaf4",
    # 0047_agent_artifact_invalidations
    "8f221dac576993ff8bdd9c80faaacbaad959cb54832d5f775c5f46d6a35eead0":
        "800ffc9f11d0b08134b358f602a91f5a24b82784289b07493f2c1f64416fd874",
}
