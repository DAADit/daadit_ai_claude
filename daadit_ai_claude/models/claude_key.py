# -*- coding: utf-8 -*-
"""Ordered Anthropic keys."""
from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


class ClaudeFallbackKey(models.Model):
    _name = "daadit.ai.claude.key"
    _description = "Anthropic API key"
    _order = "sequence, id"

    name = fields.Char(string="Naam", required=True)
    owner_id = fields.Many2one(
        "res.users", string="Eigenaar",
        default=lambda self: self.env.user, ondelete="restrict",
        domain=[("share", "=", False)],
    )
    sequence = fields.Integer(
        string="Prioriteit", default=20,
        help="Een lager getal wordt eerder gebruikt.")
    active = fields.Boolean(string="Actief", default=True)
    is_main = fields.Boolean(
        string="Hoofdsleutel", readonly=True, copy=False, default=False)
    api_key = fields.Char(
        string="Reserve-sleutel Anthropic (bijv. persoonlijke sleutel van Nick)",
        copy=False, groups="base.group_system",
        help="Anthropic-sleutel (sk-ant-...). De hoofdsleutel zelf wordt "
             "beheerd in de bestaande instellingen.",
    )
    last_error = fields.Char(string="Laatste fout", readonly=True, copy=False)
    last_error_at = fields.Datetime(
        string="Laatste fout op", readonly=True, copy=False)
    cooldown_until = fields.Datetime(
        string="Overslaan tot", readonly=True, copy=False)
    last_used = fields.Datetime(
        string="Laatst succesvol gebruikt", readonly=True, copy=False)
    notified_on = fields.Char(readonly=True, copy=False)

    @api.constrains("api_key", "is_main", "owner_id")
    def _check_key(self):
        for rec in self.sudo():
            if rec.is_main:
                if rec.api_key:
                    raise ValidationError(_(
                        "Wijzig de hoofdsleutel via de bestaande instellingen "
                        "voor Anthropic."))
            elif not (rec.api_key or "").strip():
                raise ValidationError(_("Vul een Anthropic-reservesleutel in."))
            elif not rec.owner_id:
                raise ValidationError(_("Kies de eigenaar van de reservesleutel."))
        if self.sudo().with_context(active_test=False).search_count(
                [("is_main", "=", True)]) > 1:
            raise ValidationError(_("Er kan maar één hoofdsleutel zijn."))

    @api.model_create_multi
    def create(self, vals_list):
        cleaned = []
        for vals in vals_list:
            vals = dict(vals)
            if isinstance(vals.get("api_key"), str):
                vals["api_key"] = vals["api_key"].strip()
            if vals.get("is_main") and not self.env.su:
                raise UserError(_("De hoofdsleutel wordt door de module aangemaakt."))
            cleaned.append(vals)
        return super().create(cleaned)

    def write(self, vals):
        vals = dict(vals)
        if "is_main" in vals:
            if any(bool(vals["is_main"]) != rec.is_main for rec in self):
                raise UserError(_("Het type van een sleutel kan niet worden gewijzigd."))
        if isinstance(vals.get("api_key"), str):
            vals["api_key"] = vals["api_key"].strip()
            vals.update({
                "last_error": False,
                "last_error_at": False,
                "cooldown_until": False,
            })
        return super().write(vals)

    def unlink(self):
        if any(rec.is_main for rec in self):
            raise UserError(_("De hoofdsleutel kan niet uit deze lijst worden verwijderd."))
        return super().unlink()

    def action_reset_cooldown(self):
        self.write({"cooldown_until": False})
        return True
