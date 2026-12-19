# TODO review

Read the target note and the immutable batch snapshot. Do not rerun extraction.

- Preserve all existing TODO text and checkbox states unless explicit task-specific completion evidence or the owner authorizes a change.
- A matching title, project, prompt, file, elapsed duration, commit count or tool count establishes activity, not completion. Never apply a tool-count threshold.
- A passed focused test proves only its tested behavior, not every matching TODO. Identify the actual deliverable before checking a task.
- Without such evidence, leave unchecked items unchecked. Summarize observed work under Sessions, not as invented completed TODOs.
- Do not append unplanned work as checked tasks from session titles. Do not turn informational or zero-tool sessions into accomplishments.
- Return remaining unchecked items once, without duplicating them on reruns.
- During an explicitly authorized correction, remove only previously generated false checkmarks/tasks whose provenance is known. Never uncheck or delete user-authored tasks by assumption.
