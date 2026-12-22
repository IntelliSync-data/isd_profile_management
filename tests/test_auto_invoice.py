# -*- coding: utf-8 -*-
from unittest import SkipTest

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestAutoInvoice(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if 'account.move' not in cls.env:
            raise SkipTest('Auto Create Invoice needs the Invoicing app')
        cls.param = cls.env['ir.config_parameter'].sudo()
        step = cls.env['profile.step'].create({'name': 'Step 1', 'cost': 0.0})
        cls.package = cls.env['profile.management'].create({
            'name': 'Goi Test', 'state': 'active', 'package_cost': 1500.0, 'step_ids': [(6, 0, step.ids)]})
        cls.buyer = cls.env['res.partner'].create({'name': 'Khach Mua', 'email': 'buyer@invoice.test'})

    def _settings(self, stage=True, auto=True):
        self.param.set_param('isd_profile_management.pm_enable_invoiced_stage', str(stage))
        self.param.set_param('isd_profile_management.pm_auto_create_invoice', str(auto))

    def _order(self, **vals):
        return self.env['user.profile'].create(dict(
            partner_id=self.buyer.id, profile_id=self.package.id, locked_cost=1500.0, **vals))

    def test_completed_order_is_invoiced(self):
        self._settings()
        order = self._order()
        self.assertTrue(order.show_invoiced_stage)
        order.write({'state': 'completed'})
        self.assertEqual(order.state, 'invoiced')
        move = self.env['account.move'].browse(order.invoice_move_ref)
        self.assertEqual(move.state, 'posted')
        self.assertEqual(move.move_type, 'out_invoice')
        self.assertEqual(move.partner_id, self.buyer)
        self.assertEqual(move.amount_total, 1500.0, 'the order price, no tax on top')
        self.assertEqual(move.invoice_origin, order.order_code or order.name)
        self.assertEqual(order.invoice_number, move.name)
        self.assertEqual(order.invoice_date, move.invoice_date)
        self.assertEqual(order.action_view_invoice()['res_id'], move.id)
        # Completing again does not invoice twice
        self.assertFalse(order.can_create_invoice)

    def test_off_keeps_todays_flow(self):
        self._settings(auto=False)
        order = self._order()
        order.write({'state': 'completed'})
        self.assertEqual(order.state, 'completed')
        self.assertFalse(order.invoice_move_ref)
        # Auto on but the Invoiced stage off: nothing either
        self._settings(stage=False, auto=True)
        other = self._order()
        other.write({'state': 'completed'})
        self.assertEqual(other.state, 'completed')
        self.assertFalse(other.invoice_move_ref)

    def test_failure_leaves_the_order_completed(self):
        self._settings()
        free = self.package.copy({'name': 'Free', 'package_cost': 0.0})
        order = self.env['user.profile'].create({'partner_id': self.buyer.id, 'profile_id': free.id})
        self.assertFalse(order.total_cost)
        order.write({'state': 'completed'})
        self.assertEqual(order.state, 'completed', 'a zero order is not invoiced')
        self.assertFalse(order.invoice_move_ref)

        order = self._order()
        Move = type(self.env['account.move'])
        original = Move.action_post

        def boom(moves):
            raise UserError('journal closed')
        Move.action_post = boom
        try:
            order.write({'state': 'completed'})
        finally:
            Move.action_post = original
        self.assertEqual(order.state, 'completed')
        self.assertFalse(order.invoice_move_ref)
        self.assertIn('journal closed', order.message_ids[:1].body)
        self.assertTrue(order.can_create_invoice)
        # The button tries again
        order.action_create_invoice()
        self.assertEqual(order.state, 'invoiced')
        self.assertTrue(order.invoice_move_ref)

    def test_settings(self):
        settings = self.env['res.config.settings'].create({
            'pm_enable_invoiced_stage': False, 'pm_auto_create_invoice': True})
        self.assertTrue(settings.pm_invoicing_installed)
        # The settings form reads it through onchange, not create
        form = self.env['res.config.settings'].onchange({}, [], {'pm_invoicing_installed': {}})
        self.assertTrue(form['value']['pm_invoicing_installed'])
        settings.execute()
        self.assertNotEqual(self.param.get_param('isd_profile_management.pm_auto_create_invoice'), 'True',
                            'no auto invoicing without the Invoiced stage')
        self.env['res.config.settings'].create({
            'pm_enable_invoiced_stage': True, 'pm_auto_create_invoice': True}).execute()
        self.assertEqual(self.param.get_param('isd_profile_management.pm_auto_create_invoice'), 'True')
