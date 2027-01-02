"""What a user can do about a refusal, in plain words.

Programs compare the code. These sentences are for people, and may change at any time. A sentence never quotes a file, a
question or an address, so it is safe wherever its code is.
"""

from __future__ import annotations

import re

_CHECK = "Run `panestria doctor`; it names what is wrong and how to repair it."
_RESTART = (
    "Restart the server: press Ctrl+C and run `panestria serve` again, or run `systemctl --user restart panestria` if "
    "it is a service."
)

_ALREADY = (
    "Panestria already runs on this computer, in another terminal or as a service. Use that one, or stop it first."
)
_OTHER_TABLES = (
    "The database does not fit this version of Panestria. If Panestria is newer, make a backup, then run `panestria db "
    "upgrade`. If the database is newer, install the newer Panestria again."
)
_OTHER_ADDRESS = (
    "The page was opened at another address than the one of the server, or its session has ended. Open the address "
    "that `panestria serve` prints, and pair again."
)

EXPLANATIONS: dict[str, str] = {
    # Before a question is answered.
    "battery_or_power_unknown": "The computer runs on battery, and Ask waits for mains power. Connect the charger. "
    'Or set "allow_battery": true, without "require_ac_power", in local.json and restart the server.',
    "power_unknown_ac_required": "Your settings allow Ask only on mains power, and no mains supply can be seen. "
    'Remove "require_ac_power" from local.json and restart the server.',
    "foreground_ram_pressure": "Too little memory is free: Ask needs about 4.5 GB, so that your other programs stay "
    "fast. Close a program or some browser tabs, then ask again.",
    "disk_pressure": "Less than 2 GB of the disk is free. Free some space, then try again.",
    "capacity_unknown": "Panestria cannot see how much memory or disk space is free. " + _CHECK,
    "cpu_headroom_unknown_or_insufficient": "Ask needs a computer with at least 4 logical processor cores.",
    "computer_too_small_for_model": "This computer is too small for the local model, which needs 4 processor "
    "threads and 4.5 GB of free memory. So Ask and everything else that needs it is off here. The page, your agents "
    "and your memories work.",
    "gpu_pressure_or_unknown": "Too little memory of the graphics card is free: the model needs 3.5 GB. Close a "
    "program that uses the card, such as a game. Or run `panestria model graphics-card off` and restart Panestria.",
    "gpu_initialization_unavailable": "The graphics card does not work now, usually because its driver was updated. "
    "Restart the computer. If you restart only Panestria, the local model runs on the processor.",
    "gpu_runtime_unsupported": "Panestria finds no Nvidia graphics card with a working driver, so the local model runs "
    "on the processor. If this computer has such a card, install its driver and restart the computer.",
    "gpu_driver_library_missing": "A file of the Nvidia driver is missing, so the local model runs on the processor. "
    "Install the driver again, then restart the computer.",
    "gpu_ollama_files_missing": "Ollama has no files for graphics cards here, so the local model runs on the "
    "processor. Install Ollama again to bring them back.",
    "gpu_memory_too_small": "The graphics card has less than 3.5 GB of memory. That is too little for the local model, "
    "so the model runs on the processor.",
    "graphics_card_and_pinned_model": "Your settings pin the exact model, and that works only on the processor. Remove "
    '"pin_model_manifest" from local.json first.',
    "queue_capacity": "Too many questions are waiting already. Wait for their answers, then ask again.",
    "queued_deadline_exceeded": "The model was busy with another question for too long. Ask again.",
    "model_busy": "The model is busy with another task. Ask again in a moment.",
    "model_capacity": "The model is busy with another task. Ask again in a moment.",
    "admissions_stopped": "The server is stopping and takes no more questions. " + _RESTART,
    "context_budget_exceeded": "The question is too long for the local model. Ask it in fewer words.",
    "pinned_context_budget_exceeded": "The question and your pinned memories together are too long for the local "
    "model. Ask in fewer words, or unpin a memory.",
    "invalid_ask": "The question is empty, longer than 4,096 bytes, or not plain text.",
    # While it is answered.
    "model_timeout_or_response_unknown": "The model did not finish its answer in time, or it stopped. Ask again; a "
    "shorter question or fewer other programs help.",
    "model_output_incomplete": "The model stopped before its answer was complete. Ask again.",
    "model_unavailable": "The local model does not answer. " + _RESTART,
    "model_not_ready": "The local model does not run. " + _RESTART,
    "model_catalog_unavailable": "The local model does not answer as it should. " + _RESTART,
    "model_request_rejected": "The local model refused this question. Ask again; if that does not help, restart the "
    "server.",
    "model_stream_invalid": "The local model sent something that is no answer. Ask again.",
    "model_profile_not_enforced": "Docker did not keep the limits for the local model, so it was not used. " + _CHECK,
    "ask_not_admissible": "There was not enough time left for this question, or it was stopped. Ask again.",
    "memory_stale": "A memory changed while the question was prepared. Ask again.",
    "ask_unavailable": "The server refused this question and gave no reason that can be read. Ask again.",
    "ask_cancelled": "You stopped this question.",
    "owner_cancelled": "You stopped this question.",
    "connection_unconfirmed_check_receipt": "The connection broke, so it is not known what became of the last "
    "request. Look at its receipt before you repeat it.",
    "request_cancelled": "The question was cancelled, or its window was closed before the answer was complete.",
    "server_stopped_before_answer": "The server stopped before this question had an answer. Ask again.",
    "request_unavailable": "The server gave no answer that can be read, so nobody knows here what became of this "
    "question. Ask it again.",
    # Agent threads.
    "thread_not_running": "No program runs for this thread, so it takes no message. Start it first.",
    "thread_already_running": "A program for this thread runs already.",
    "old_program_not_confirmed_gone": "The last program of this thread may still run. It can start again when "
    "Panestria has confirmed that nothing is left of it.",
    "fleet_full": "As many agents run as this computer may run at the same time. End one, then try again.",
    "fleet_not_ready": "Panestria is still checking what an earlier server left running. Try again in a moment.",
    "too_many_thread_orders": "Too many messages wait for this agent. Stop it, or wait until it has taken them.",
    "request_not_waiting": "This request does not wait any more: it was answered, its time is over, or the agent took "
    "it back.",
    "thread_policy_changed": "Your settings changed after this agent started, so nothing it asks for can be allowed. "
    "End the thread, and start it again.",
    "invalid_thread_order": "Only a message has a text, and a message needs one.",
    "agent_unavailable": "This agent cannot be used on this computer.",
    "too_many_handovers": "Too much work from the Claude desktop app waits on the page already. Start some of it "
    "there, or remove it.",
    "handover_already_started": "This work was started already, so it cannot be removed from the list. Stop the work "
    "itself.",
    "extension_file_exists": "There is another file with the name panestria.mcpb in that folder, and it stays as it "
    "is. Choose another folder with --to.",
    "extension_file_not_written": "The file for the Claude desktop app, or its key, could not be written. Look "
    "whether the folder exists, belongs to you, and has free space.",
    "extension_key_not_removed": "The key of the Claude desktop app could not be deleted, so the app may still be "
    "connected. Look whether the folder of Panestria belongs to you, and try again.",
    "agent_project_not_usable": "An agent works in a copy of your project, and this folder cannot be copied. Give its "
    "whole path, or from ~/ on. It must be yours, and the top folder of a complete Git repository with a commit. The "
    "log of the server says what is wrong.",
    "agent_copy_failed": "The project could not be copied for this agent, for example because the disk is full or "
    "slow. The log of the server says which step failed.",
    "thread_files_being_deleted": "The files of this work are being deleted right now. Look again in a moment.",
    "agent_files_not_deleted": "Not all files of this work could be deleted. Nothing else was touched. Look whether "
    "the disk works and the files belong to you, and delete them again.",
    "agent_changes_not_read": "What this AI changed could not be read, so nothing was taken over. Your project is as "
    "it was. Try again. If it stays like this, the log of the server says why.",
    "agent_changes_too_large": "There are too many files, or too big ones, to take over at once: at most 10,000 "
    "changed files with 256 MB together, and 1,000,000 files in all. Often a program made them. Ask the AI to delete "
    "them.",
    "agent_changes_moved": "The files changed after you looked at them, so nothing was taken over. Look at them again.",
    "agent_changes_none": "There is nothing to take over. The files are as they were when this work began.",
    "agent_base_gone": "Your project does not have the commit any more that this work began with, so its changes "
    "cannot be compared. Nothing was changed.",
    "agent_branch_not_made": "The new branch could not be made in your project. No branch and no file there was "
    "changed. The log of the server says why.",
    "agent_copy_missing": "The files that this agent worked on are not there, so it cannot go on. If they are on a "
    "disk that is not connected, connect it. Otherwise start a new thread.",
    "fleet_closed": "The server is stopping, so it starts nothing more. Try again when it runs.",
    "process_ended": "The program of this agent has ended by itself, or it could not start. The log of the server may "
    "say why.",
    "invalid_thread_text": "The text is empty, too long, or contains characters that cannot be stored.",
    # The program of an agent and its container.
    "agent_not_supported": "Panestria cannot run this agent yet.",
    "agent_program_missing": "Panestria has no copy of the program of this agent, or the copy was changed. Run "
    "`panestria agents add` with the name of the agent.",
    "agent_program_not_installed": "The program of this agent, or a part of it, was not found on this computer. "
    "Install it as its vendor says. If it is installed, name its folder with `--from`.",
    "agent_program_not_tested": "The program that was found is not one of the tested versions, or only a "
    "script that starts it, so it was not taken over. The guide for the first steps says how to get a tested one. "
    "If you have it already, name its folder with `--from`.",
    "agent_docker_unavailable": "Docker does not answer, and without it no agent can start. " + _CHECK,
    "agent_docker_too_old": "No agent can start, because this Docker cannot keep one away from the rest of this "
    "computer. Panestria needs Docker 28 or newer for that. Update Docker, then try again.",
    "agent_image_missing": "The image for the containers of the agents is not on this computer. Run `panestria sandbox "
    "prepare-image`.",
    "agent_state_not_private": "Panestria cannot use the folder in which it keeps what belongs to this agent. It must "
    "be a plain folder that is reached without any link and that only you have access to, on a disk that is not full.",
    "agent_gate_unavailable": "Panestria could not open the gate through which this agent reaches its vendor, so "
    "nothing was started. Docker may have no room for one more network, or not work as Panestria expects. The log "
    "says more.",
    "agent_sign_in_missing": "Nobody is signed in to this agent in Panestria yet, and a sign-in elsewhere on this "
    "computer does not count. Run `panestria agents sign-in` with the name of the agent.",
    "agent_sign_in_damaged": "The file with the sign-in of this agent in Panestria is empty, too large, open to others "
    "or not a plain file, so nothing was started. Run `panestria agents sign-in` with the name of the agent.",
    "agent_sign_in_not_offered": "This agent gave no page and code to sign in with. Its service may not be reachable "
    "now, or signing in with a device code may be off in the security settings of your ChatGPT account.",
    "agent_sign_in_failed": "The sign-in was not completed, for example because the code was too old. Nothing has "
    "changed; start again to get a new code.",
    "agent_sign_in_under_way": "Somebody is signing in to this agent already. Finish that sign-in or stop it, and then "
    "try again.",
    "agent_folder_refused": "No agent may work where this Panestria keeps its data. The path of its folder must "
    "have no comma and no link in it, and not lie in a folder of the system or with sign-ins, such as `.codex`. "
    "PANESTRIA_HOME names another one.",
    "agent_container_refused": "Panestria could not make a container with all the limits that this agent must have, "
    "so nothing was started. The log says why.",
    # Anything that is sent to the server.
    "idempotency_conflict": "This id was used before, for something else. Nothing was changed.",
    "effect_digest_mismatch": "What you answered is not what waits now. Look at it again, then answer.",
    "body_too_large": "This is too long for one message. Send it in parts.",
    # The start of the server.
    "setup_required": "Panestria is not set up on this computer. Run `panestria setup`.",
    "primary_in_use": _ALREADY,
    "primary_controller_still_running": _ALREADY,
    "local_bind_unavailable": "The port of Panestria is in use. Perhaps Panestria already runs, in another terminal "
    "or as a service. If not, stop the other program, or choose another `bind_port` in local.json.",
    "database_unavailable": "The database of Panestria does not answer. " + _CHECK,
    "database_or_resource_unavailable": "The database of Panestria does not answer, or the computer's state cannot "
    "be read. " + _CHECK,
    "database_schema_not_current": _OTHER_TABLES,
    "local_schema_migration_required": _OTHER_TABLES,
    "database_schema_newer_than_package": "A newer version of Panestria has made this database. Install that version "
    "again.",
    "database_lock_timeout": "Another program held the database for too long. Try again in a moment.",
    "database_statement_timeout": "The database took too long. Try again in a moment, with fewer other programs.",
    "policy_unconfigured": "The setup is not complete. Run `panestria setup` again; it continues where it stopped.",
    "model_missing_or_digest_mismatch": "The local model is not complete. Run `panestria model pull`.",
    "model_blob_invalid": "A file of the local model is damaged. Run `panestria model pull`; it loads only what is "
    "wrong.",
    "ollama_installation_missing": "Ollama, which runs the local model, is not installed. " + _CHECK,
    "model_runtime_unavailable": "Docker does not answer. " + _CHECK,
    "model_runtime_operation_failed": "Docker refused to start or stop the local model. " + _CHECK,
    "model_cold_start_unavailable": "The local model did not start within 25 seconds. Close some programs and start "
    "the server again.",
    "model_manifest_mismatch": "The local model or Ollama has changed since the server started. " + _RESTART,
    "existing_model_service_preserved": "Another Panestria on this computer has left its model behind, or still "
    "uses it, so nothing was removed. " + _CHECK,
    "model_orphan_owner_unknown": "A model container is left, and nobody can prove that its server has ended, so it "
    "was not removed. " + _CHECK,
    "model_socket_directory_not_private_or_busy": "Another program uses the folder of the local model, or others "
    "may read it. " + _CHECK,
    "nonroot_runtime_required": "Do not run Panestria as root. Start it as your own user.",
    "local_startup_failed": "The server could not start. " + _CHECK,
    "local_runtime_unavailable": "The server could not read or write one of its files. " + _CHECK,
    # Settings.
    "invalid_local_configuration": "The file local.json has a setting that is unknown or wrong, or that contradicts "
    "another one. " + _CHECK,
    "invalid_local_token": "The token file of this installation is damaged. " + _CHECK,
    "local_file_must_be_private": "Other users can read or change a private file of Panestria, or it is not yours. "
    + _CHECK,
    "local_directory_must_be_private": "Other users can open a private folder of Panestria, or it is not yours. "
    + _CHECK,
    "local_runtime_directory_not_private": "Other users can open the working folder of Panestria, or it is not yours. "
    + _CHECK,
    "primary_lock_directory_not_private": "Other users can open the folder in which Panestria notes that it runs, or "
    "it is not yours. " + _CHECK,
    "primary_lock_not_private": "Other users can read the file in which Panestria notes that it runs, or it is not "
    "yours. " + _CHECK,
    "local_file_unavailable": "A file of this installation is missing or cannot be read. " + _CHECK,
    "local_file_size_limit": "A file of this installation is empty or too large. " + _CHECK,
    "local_path_invalid": "The file local.json must name each file and folder with its whole path, and none may be a "
    "link.",
    "local_path_overlap": "In local.json, the folder of the model and the working folder must not be inside each "
    "other, and the folder of the model must not contain local.json or the token.",
    "stored_database_address_not_private_or_invalid": "The file with the address of the database is damaged, or "
    "other users can read it. " + _CHECK,
    "database_address_required_for_these_settings": "This local.json belongs to another installation, so the stored "
    "database is not used for it. Set PANESTRIA_DATABASE_URL to the database that belongs to it.",
    "mission_build_required": "The dashboard is not in this installation. Install Panestria again; in a copy of the "
    "source, run `npm ci` and `npm run build` in apps/mission-control.",
    "dedicated_model_cache_required": "The folder of the local model is incomplete, or has other files in it. "
    + _CHECK,
    "local_runtime_path_too_long": "The name of this folder is too long for the connection to the model. Choose a "
    "folder nearer to your home folder.",
    # Sessions.
    "unauthorized": "The server does not accept this session or token. In a browser, enter a new code; the page says "
    "which command gives it. In a terminal, look whether the server of another installation is running.",
    "csrf_denied": "This session has ended. Pair again with a new code; the page says which command gives it.",
    "invalid_pairing_code": "This code is wrong, too old or used. Get a new one with the command that the page "
    "names; it is valid for two minutes.",
    "session_scope_denied": "This page is paired, but not for this. Enter a code for it as well, for example from "
    "`panestria pair-code --scope ask`.",
    "invalid_host": _OTHER_ADDRESS,
    "origin_denied": _OTHER_ADDRESS,
    "local_pairing_unavailable": "The server does not answer, or it belongs to another installation. Start this one "
    "in another terminal with `panestria serve`.",
    "server_scope_mismatch": "The running Panestria belongs to another installation. Stop it, and start this one with "
    "`panestria serve`.",
    "authentication_lost": "The running Panestria does not accept the token of this installation. Stop it, and start "
    "this one with `panestria serve`.",
    "rate_limited": "Too many requests came within one minute. Wait a minute, then try again.",
    "server_busy": "The server has too many open connections. Close some of its pages, then try again.",
    "not_found": "This does not exist, or it belongs to another project.",
    # Memories.
    "panestria_home_must_be_absolute": "PANESTRIA_HOME is not an absolute path; write it from the beginning, like "
    "/home/you/panestria.",
    "home_folder_unknown": "This user has no home folder; set PANESTRIA_HOME, or name local.json with --config.",
    "memory_unanswered": "Panestria did not answer in time; try again.",
    "memory_answer_unusable": "Another program answers at the address of Panestria; stop it, or choose another "
    "bind_port in local.json.",
    "memory_change_unconfirmed": "Panestria did not confirm the change, so it may or may not be saved; look at it "
    "with `panestria memory list`.",
    "ask_not_configured": "The running Panestria has no Ask and so no memories; start it with `panestria serve`.",
    "memory_text_missing": "There is no text to save; write it after the command, for example "
    '`panestria memory add "I drink tea, not coffee."`.',
    "memory_text_twice": "The text is given twice; use either the argument or --file.",
    "memory_text_too_long": "The text is longer than 4096 bytes; save one fact at a time.",
    "memory_text_invalid": "The text is not plain UTF-8 text; save it as UTF-8 and try again.",
    "memory_file_unreadable": "The file cannot be read; check its name and its permissions.",
    "memory_key_invalid": "A key needs 1 to 128 characters; choose a short word such as `drink`.",
    "memory_time_invalid": "This is not a day or a time; write it like 2027-01-31 or 2027-01-31T18:00.",
    "memory_time_order": "The end has to be later than now and later than the start; choose another --until or --from.",
    "memory_words_invalid": "Search needs some words, at most 1000 bytes; write words from the memory.",
    "memory_id_invalid": "This is not the id of a memory; write at least its first 4 characters, as shown by "
    "`panestria memory list`.",
    "memory_id_ambiguous": "More than one memory has an id that begins like this; write more characters of it, as "
    "shown by `panestria memory list --json`.",
    "memory_unknown": "No memory has this id; look at the ids with `panestria memory list`.",
    "invalid_memory_query": "Panestria cannot use this id or these words; look at the ids with "
    "`panestria memory list`.",
    "memory_suppressed": "This memory is forgotten; restore it first with `panestria memory restore ID`.",
    "memory_purged": "This memory is deleted for good; what is left of it shows `panestria memory show ID`.",
    "memory_purge_needs_yes": "Nobody can answer a question here; look at the memory first, then repeat the command "
    "with --yes.",
    "memory_purge_begun": "The deletion of this memory has begun, so it does not come back; finish it with "
    "`panestria memory purge ID`.",
    "memory_purge_declined": "Nothing is deleted; the memory is as it was.",
    "memory_purge_unconfirmed": "Panestria did not confirm that the memory is deleted; wait a minute, then run the "
    "same command again.",
    "memory_pin_budget_exceeded": "The pinned memories would not fit beside a question any more; shorten this one, or "
    "unpin another one.",
    "memory_pin_limit_exceeded": "Too many memories are pinned; unpin one first.",
    "memory_key_pinned": "Ask uses the newest memory with a key, so an older one cannot be pinned; correct or unpin "
    "the pinned one, or forget the newer one.",
    "memory_pin_needs_own_text": "This memory began as a note from a Build, so it cannot be pinned, also not after "
    "a correction; save what matters in your own words as a new memory, and pin that. If the note is pinned, unpin it "
    "before you correct it.",
    "pinned_memory_limit": "Too many memories are pinned to search; unpin some of them first.",
    # Any command.
    "version_conflict": "Somebody changed this at the same moment, so your change was not saved. Look at it again, "
    "then repeat your change.",
    "server_not_running": "Panestria is not running. Start it in another terminal with `panestria serve`.",
    "api_unavailable": "No server answers at this address. Look at the address, and whether its server runs.",
    "ask_input_or_api_unavailable": "The question is empty or longer than 4,096 bytes, or the server does not "
    "answer. Check that `panestria serve` runs.",
    "interactive_terminal_required": "This command asks you something, so it needs a terminal and not a pipe or a "
    "file.",
    "terminal_unavailable_check_setup": "This terminal cannot show the window. Make it larger, or use `panestria "
    "ask` or the browser.",
    "project_and_token_file_required": "Give --project and --token-file together. Without these two and without "
    "--base-url, Panestria uses this installation.",
    "invalid_database_url": "PANESTRIA_DATABASE_URL is missing or is no address of a PostgreSQL database. "
    "`panestria setup` makes a database and remembers its address.",
    "database_disk_full": "The disk of the database is full. Free some space, then try again.",
    "operating_system_error": "The computer refused to read or write something. The word after `error` says why, for "
    "example ENOSPC for a full disk.",
    "internal_error": "This is a mistake in Panestria. The terminal of the server, or `panestria service logs`, has a "
    "line about it. Please report that line and what you did.",
    "unexpected_error": "This is a mistake in Panestria. Please report it with this line and what you did.",
    # Build.
    "foreground_capacity_wait": "The Build waits for more free memory, disk space or processor cores, or for mains "
    "power.",
    "scoped_gateway_disk_space_low": "The worker was stopped because this computer's disk is nearly full: less than "
    "512 MiB were free. Free some disk space before the next Build.",
    "scoped_gateway_workspace_quota_exceeded": "The worker was stopped because its working folder became too large: "
    "the files and folders in it may take 1 GiB together. Ask for a change that needs less space.",
}


def explain(code: str) -> str | None:
    """The sentence for a code, or None if there is none. Any text may come in, also one from another program."""
    return EXPLANATIONS.get(code) if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code) else None
