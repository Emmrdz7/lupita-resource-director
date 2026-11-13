from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from work_control.config import ConfigError
from work_control.router import infer_mode


class TaskIntentTests(unittest.TestCase):
    def test_spanish_maintenance_requests_dispatch_build(self) -> None:
        requests = (
            "Audita y mejóralo hasta el extremo",
            "Corrige los errores del Master",
            "¿Puedes implementar la CLI independiente?",
            "Quiero que arregles el Director",
            "Ayúdame a agregar pruebas para Jev",
            "Crea una herramienta para los repositorios",
            "Actualiza la configuración local",
            "Añade validación a este módulo",
            "Optimízalo y ejecuta las pruebas",
            "Implementa el plan de arquitectura",
        )
        for task in requests:
            with self.subTest(task=task):
                self.assertEqual(infer_mode(task), "build")

    def test_explanations_do_not_authorize_edits(self) -> None:
        requests = (
            "Explica cómo arreglar este fallo",
            "Explícame cómo implementar el cambio",
            "Dime cómo crear la herramienta",
            "Dime si puedes implementar esta herramienta",
            "¿Cómo puedo mejorar el Director?",
            "Revisa cómo implementar la CLI",
            "Ayúdame a entender cómo modificar la configuración",
            "Describe el comando fix del proveedor",
        )
        for task in requests:
            with self.subTest(task=task):
                self.assertEqual(infer_mode(task), "review")

    def test_review_constraints_remain_read_only(self) -> None:
        requests = (
            "Audita los repositorios",
            "Solo revisa si se puede implementar esta idea",
            "Busca cómo corregir errores sin hacer cambios",
            "Evalúa cómo mejorar la CLI; no modifiques archivos",
            "Revisa la propuesta; no hagas cambios",
            "No implementes todavía la propuesta; revisa sus riesgos",
        )
        for task in requests:
            with self.subTest(task=task):
                self.assertEqual(infer_mode(task), "review")

    def test_planning_requests_remain_read_only(self) -> None:
        requests = (
            "Haz un plan para implementar el Master",
            "Crea un plan para corregir el fallo",
            "Diseña una arquitectura para mejorar Jev",
            "Planifica cómo actualizar todos los repositorios",
            "Analiza la arquitectura del Director",
            "Prepara un plan para crear la CLI sin modificar archivos",
        )
        for task in requests:
            with self.subTest(task=task):
                self.assertEqual(infer_mode(task), "plan")

    def test_explicit_modes_and_transcripts_keep_precedence(self) -> None:
        self.assertEqual(infer_mode("Corrige el Master", "review"), "review")
        self.assertEqual(infer_mode("Explica cómo corregirlo", "build"), "build")
        self.assertEqual(infer_mode("Implementa el cambio", has_transcript=True), "meeting")
        self.assertEqual(infer_mode("Explica el cambio", "plan", has_transcript=True), "plan")
        with self.assertRaises(ConfigError):
            infer_mode("Corrige el error", "invalid")

    def test_english_routes_still_work(self) -> None:
        for task, expected in (
            ("Fix the Director", "build"),
            ("Review the Director", "review"),
            ("Plan the architecture", "plan"),
            ("Open Chrome", "browser"),
            ("Investigate production outage", "critical"),
        ):
            with self.subTest(task=task):
                self.assertEqual(infer_mode(task), expected)


if __name__ == "__main__":
    unittest.main()
