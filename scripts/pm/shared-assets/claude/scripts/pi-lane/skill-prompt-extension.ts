import { readFileSync } from "node:fs";
import { formatSkillsForPrompt, type ExtensionAPI } from "@earendil-works/pi-coding-agent";

export default function (pi: ExtensionAPI) {
	const manifest = process.env.PI_PROXY_SKILL_PATHS;
	if (!manifest) return;
	const { paths, descriptionChars } = JSON.parse(readFileSync(manifest, "utf8"));
	pi.on("before_agent_start", ({ systemPrompt, systemPromptOptions }) => {
		const skills = systemPromptOptions.skills ?? [];
		const original = formatSkillsForPrompt(skills);
		if (!original) return;
		// Replace only Pi's rendered skill section. Preserve the rest of the system prompt and the native skill paths.
		const start = systemPrompt.lastIndexOf(original);
		if (start === -1) return;
		const compact = formatSkillsForPrompt(skills.map((skill) => {
			const cap = paths[skill.filePath] === "name-only" ? Math.min(64, descriptionChars) : descriptionChars;
			const description = skill.description.replace(/\s+/g, " ").trim();
			return { ...skill, description: description.length <= cap ? description : `${description.slice(0, cap - 1).trimEnd()}…` };
		}));
		return { systemPrompt: systemPrompt.slice(0, start) + compact + systemPrompt.slice(start + original.length) };
	});
}
