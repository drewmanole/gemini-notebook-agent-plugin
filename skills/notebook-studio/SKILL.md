---
name: notebook-studio
description: Create or check Gemini Notebook Automation Studio artifacts, or download a completed audio overview, slide deck, report, quiz, video, or other Studio artifact.
---

# Notebook Studio

Understand requests and respond in the user's language unless the user asks for a different language.

1. Use the specified notebook URL or ID. If the user gives a title, match it with `notebook_list`. If more than one notebook matches, ask which one to use. Use `notebook_get` to find the IDs of sources the user selects.
2. For a new artifact, use `studio_status` with `action="list_types"` if you need to check the available types or options. Follow any confirmation request from `studio_create`. Use `confirm=true` only after the user clearly authorizes the exact notebook and artifact requested. For an existing artifact, use `studio_status` to find its ID.
3. Keep the returned `artifact_id`. Call `studio_status` with this ID until it shows completion or failure, or until the available time expires. If creation has an uncertain result, check the notebook's Studio artifacts before any new request. Report the state that the server returned.
4. When the user asks for a local file, call `download_artifact` with the exact notebook ID, artifact type and ID, requested format, and a path relative to the download directory. After the tool reports success, give the user the returned file path. If the download is still pending or fails, give the stage and error that the tool returned.

Use `export_artifact` for a requested Google Docs or Sheets export only when the user authorizes that additional write. If a required tool is unavailable, report the step that is blocked.
