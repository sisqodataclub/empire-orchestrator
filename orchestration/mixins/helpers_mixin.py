import os, re, json, hashlib, subprocess, threading, time
from datetime import datetime
from typing import List, Dict, Any

from dotenv import load_dotenv
from ceo_state import CEOScratchpad, SharedState
from empire_tools import library_collection, logs_collection
from tools.internet_search_tool import internet_search as pure_duckduckgo_scrape
from mental_framework import detect_domains, render_framework_block, build_worker_brief, query_on_blocker, load_framework

class HelpersMixin:
    """Utility methods used across the ActiveTask class."""

    def create_logger(self, agent_name, role_color):
        def log_step(text, is_tool=False):
            if is_tool:
                self.logs.append(f"    ↳ [bold yellow]🛠️  {text}[/bold yellow]")
            else:
                if len(text) > 300:
                    text = text[:297] + "..."
                self.logs.append(f"[{role_color}]{agent_name}[/]: [dim]💭 {text}[/dim]")
        return log_step

    def save_history_to_disk(self):
        directory = os.path.join(os.getcwd(), "ai_civilization", "mission_logs")
        os.makedirs(directory, exist_ok=True)
        file_path = os.path.join(directory, f"mission_{self.id}.json")
        with open(file_path, 'w', encoding='utf-8') as f:
            json.dump(self.conversation_history, f, indent=4)

    def inject_learned_directive(self, agent_role: str, coaching_tip: str) -> None:
        if not agent_role or not coaching_tip:
            return
        filename = os.path.join("ai_civilization", agent_role.lower().replace(" ", "_") + ".json")
        try:
            if os.path.exists(filename):
                with open(filename, "r", encoding="utf-8") as f:
                    dna = json.load(f)
            else:
                dna = {}
            directives = dna.get("learned_directives", [])
            if coaching_tip not in directives:
                directives.append(coaching_tip)
            dna["learned_directives"] = directives[-10:]
            with open(filename, "w", encoding="utf-8") as f:
                json.dump(dna, f, indent=4)
            self.logs.append(f"  [bold green]🧬 DNA INJECTED → '{agent_role}': {coaching_tip[:80]}...[/bold green]")
        except Exception as e:
            self.logs.append(f"[dim red]DNA Injection error for '{agent_role}': {e}[/dim red]")

    def generate_final_report(self):
        summary_prompt = (
            f"Analyze MISSION: {self.mission}\n"
            f"FULL HISTORY: {json.dumps(self.conversation_history, indent=2)}\n\n"
            "INSTRUCTION: Write a high-density 'Empire Intelligence Report'. ...\n"
            "\n[...]\n"
        )
        try:
            report = self.director_llm.call(messages=[{"role": "user", "content": summary_prompt}])
            return report
        except Exception as e:
            return f"Mission Complete. (Report Generation Failed: {e})"

    def intervene(self, message):
        self.logs.append(f"\n[bold red]🚨 OVERLORD INTERVENTION:[/bold red] {message}\n")
        self._clarify_count = max(0, self._clarify_count - 1)
        self.conversation_history.append({
            "step": "INTERVENTION", "agent": "OVERLORD (USER)", "instruction_text": "CRITICA