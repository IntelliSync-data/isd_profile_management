# -*- coding: utf-8 -*-
from unittest import SkipTest

from odoo.exceptions import ValidationError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestRevertToComplete(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if 'account.move' not in cls.env:
            raise SkipTest('Revert to Complete needs the Invoicing app to create an invoice to revert')
        cls.param = cls.env['ir.config_parameter'].sudo()
        cls.param.set_param('isd_profile_management.pm_enable_invoiced_stage', 'True')
        cls.param.set_param('isd_profile_management.pm_auto_create_invoice', 'True')
        step = cls.env['profile.step'].create({'name': 'Step 1', 'cost': 0.0})
        cls.package = cls.env['profile.management'].create({
            'name': 'Goi Test', 'state': 'active', 'package_cost': 1500.0, 'step_ids': [(6, 0, step.ids)]})
        cls.buyer = cls.env['res.partner'].create({'name': 'Khach Mua', 'email': 'buyer@revert.test'})
        cls.manager = cls.env['res.users'].create({
            'name': 'Manager Only', 'login': 'revert_manager@test.com', 'email': 'revert_manager@test.com',
            'groups_id': [(6, 0, [
                cls.env.ref('base.group_user').id,
                cls.env.ref('isd_profile_management.group_profile_manager').id])]})
        cls.admin = cls.env['res.users'].create({
            'name': 'Profile Admin', 'login': 'revert_admin@test.com', 'email': 'revert_admin@test.com',
            'groups_id': [(6, 0, [
                cls.env.ref('base.group_user').id,
                cls.env.ref('isd_profile_management.group_profile_admin').id])]})

    def _invoiced_order(self):
        order = self.env['user.profile'].create({
            'partner_id': self.buyer.id, 'profile_id': self.package.id, 'locked_cost': 1500.0})
        order.write({'state': 'completed'})
        self.assertEqual(order.state, 'receipted', 'auto invoice should have moved it on')
        self.assertTrue(order.invoice_move_ref)
        return order

    def test_admin_can_revert_and_invoice_is_deleted(self):
        order = self._invoiced_order()
        move_id = order.invoice_move_ref

        order.with_user(self.admin).action_revert_to_complete()

        self.assertEqual(order.state, 'completed')
        self.assertFalse(order.invoice_move_ref)
        self.assertFalse(order.invoice_number)
        self.assertFalse(order.invoice_date)
        self.assertFalse(self.env['account.move'].browse(move_id).exists(),
                          'the invoice should be gone, not just unlinked from the order')

    def test_revert_does_not_immediately_re_invoice(self):
        """The whole point is to fix something before invoicing again by hand."""
        order = self._invoiced_order()
        order.with_user(self.admin).action_revert_to_complete()
        self.assertEqual(order.state, 'completed')
        self.assertFalse(order.invoice_move_ref)
        self.assertTrue(order.can_create_invoice, 'Create Invoice should be ready to try again manually')

    def test_manager_cannot_revert(self):
        order = self._invoiced_order()
        with self.assertRaises(ValidationError):
            order.with_user(self.manager).action_revert_to_complete()
        self.assertEqual(order.state, 'receipted', 'the refused revert must not have changed anything')

    def test_cannot_revert_a_merely_completed_order(self):
        self.param.set_param('isd_profile_management.pm_auto_create_invoice', 'False')
        order = self.env['user.profile'].create({
            'partner_id': self.buyer.id, 'profile_id': self.package.id, 'locked_cost': 1500.0})
        order.write({'state': 'completed'})
        self.assertEqual(order.state, 'completed')
        with self.assertRaises(ValidationError):
            order.with_user(self.admin).action_revert_to_complete()

    def test_revert_old_data_with_no_invoice(self):
        """Orders invoiced by hand (wizard, auto off) or from before this
        feature existed have invoice_move_ref = 0: revert must still work."""
        self.param.set_param('isd_profile_management.pm_auto_create_invoice', 'False')
        order = self.env['user.profile'].create({
            'partner_id': self.buyer.id, 'profile_id': self.package.id, 'locked_cost': 1500.0})
        order.write({'state': 'completed'})
        order.action_mark_invoiced(invoice_number='MANUAL-001')
        self.assertEqual(order.state, 'invoiced')
        self.assertFalse(order.invoice_move_ref, 'no account.move behind this one')

        order.with_user(self.admin).action_revert_to_complete()

        self.assertEqual(order.state, 'completed')
        self.assertFalse(order.invoice_move_ref)
        self.assertFalse(order.invoice_number)
