# -*- coding: utf-8 -*-
import base64
import io
import logging
import pytz
import requests as http_requests
import secrets
from datetime import datetime, time
from PIL import Image
from odoo import models, fields, api, _
from odoo.exceptions import ValidationError
from odoo.http import request

_logger = logging.getLogger(__name__)


class UserProfile(models.Model):
    _name = 'user.profile'
    _description = 'User Profile Assignment'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc'

    def _message_auto_subscribe_notify(self, partner_ids, template):
        """Suppress automatic 'You have been assigned' email notifications"""
        return

    name = fields.Char(string='Name', compute='_compute_name', store=True)
    # Archiving is what a manager does instead of deleting: the order leaves the
    # list without taking its payments and history with it
    active = fields.Boolean(string='Active', default=True)
    # The reference a customer page uses. Random on purpose: the database id is
    # sequential, so anyone could walk it and read another customer's order.
    order_code = fields.Char(
        string='Order Code', copy=False, index=True, readonly=True,
        default=lambda self: self._generate_order_code(),
        help='Public reference for this order, used by the customer order page')

    _order_code_unique = models.Constraint(
        'unique(order_code)',
        'Order code must be unique!',
    )

    @api.model
    def _generate_order_code(self, length=12):
        """Unguessable, and readable out loud: no 0/O or 1/I to confuse anyone"""
        alphabet = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'
        for _attempt in range(10):
            code = ''.join(secrets.choice(alphabet) for _ in range(length))
            if not self.sudo().search_count([('order_code', '=', code)]):
                return code
        raise ValidationError(_("Could not generate a unique order code."))

    # Customer and Profile
    partner_id = fields.Many2one(
        'res.partner', string='Customer', tracking=True)
    profile_id = fields.Many2one(
        'profile.management', string='Profile', required=True, tracking=True)

    # Stage
    state = fields.Selection([
        ('new', 'New'),
        ('in_progress', 'In Progress'),
        ('pending', 'Pending'),
        ('completed', 'Completed'),
        ('receipted', 'Receipted'),
        ('invoiced', 'Invoiced'),
        ('cancelled', 'Cancelled'),
    ], string='Stage', default='new', tracking=True,
        group_expand='_group_expand_state')

    # Invoicing (only used when the Invoiced stage is enabled in Settings)
    invoice_number = fields.Char(string='Invoice Number', tracking=True, copy=False)
    invoice_date = fields.Date(string='Invoice Date', tracking=True, copy=False)
    show_invoiced_stage = fields.Boolean(compute='_compute_show_invoiced_stage')
    # The customer invoice made by Auto Create Invoice. An id, not a Many2one:
    # account.move only exists when the Invoicing app is installed, which this
    # module does not depend on.
    invoice_move_ref = fields.Integer(string='Invoice Record', copy=False, readonly=True)
    can_create_invoice = fields.Boolean(compute='_compute_show_invoiced_stage')

    # Payment Status
    payment_status = fields.Selection([
        ('not_yet_paid', 'Not Yet Paid'),
        ('half_paid', 'Half Paid'),
        ('paid', 'Paid'),
        ('returned', 'Returned'),
    ], string='Payment Status', default='not_yet_paid', tracking=True)
    # How far along the money is. A payment status may move up this ladder but
    # never back down, because stepping down would reopen an order whose money
    # has already been taken. Only an admin may step down. Returned sits level
    # with Paid: the money did arrive, it just went back out again.
    _PAYMENT_STATUS_RANK = {
        'not_yet_paid': 0, 'half_paid': 1, 'paid': 2, 'returned': 2}
    allow_half_payment = fields.Boolean(
        related='profile_id.allow_half_payment', readonly=True)
    payment_status_no_half = fields.Selection([
        ('not_yet_paid', 'Not Yet Paid'),
        ('paid', 'Paid'),
        ('returned', 'Returned'),
    ], string='Payment Status',
        compute='_compute_payment_status_no_half',
        inverse='_inverse_payment_status_no_half',
        help='The same status, for a package that is never paid in halves')

    # Progress
    progress_percentage = fields.Float(
        string='Progress %', compute='_compute_progress', store=True)

    # Dates
    start_date = fields.Date(string='Start Date', tracking=True)
    expected_completion_date = fields.Date(string='Expected Completion Date')
    actual_completion_date = fields.Date(
        string='Completed Date', readonly=True)

    # Steps
    user_step_ids = fields.One2many(
        'user.step', 'user_profile_id', string='User Steps')
    selected_step_ids = fields.Many2many(
        'user.step',
        string='Selected Steps',
        compute='_compute_selected_steps',
        help="Steps selected by the user"
    )

    # Costs
    currency_id = fields.Many2one(
        'res.currency', string='Currency',
        default=lambda self: self.env.company.currency_id,
        readonly=True)
    locked_cost = fields.Float(
        string='Locked Cost',
        help='Frozen total cost at time of first payment confirmation')
    total_cost = fields.Float(
        string='Total Cost', compute='_compute_costs', store=True,
        aggregator='sum')
    paid_amount = fields.Float(
        string='Paid Amount', compute='_compute_costs', store=True,
        aggregator='sum')
    remaining_amount = fields.Float(
        string='Remaining Amount', compute='_compute_costs', store=True,
        aggregator='sum')

    # Manager Assignment
    assigned_to = fields.Many2one(
        'res.users', string='Assigned To', default=lambda self: self.env.user)
    assigned_date = fields.Datetime(
        string='Assigned Date', default=fields.Datetime.now)

    result = fields.Text(
        string='Result', help="Result or outcome of this step", default="", required=False)

    # Notes
    notes = fields.Text(string='Notes', help='Additional notes for this profile assignment')

    # Address
    # Shown under the customer on the order, never edited from there
    partner_phone = fields.Char(
        related='partner_id.phone', string='Phone', readonly=True)
    partner_email = fields.Char(
        related='partner_id.email', string='Email', readonly=True)

    address = fields.Text(string='Address')
    accept_address = fields.Boolean(related='profile_id.accept_address')

    # Whatever the site needs to remember about this order, machine-readable and
    # namespaced by the caller. Kept on the order, not on a payment, so it
    # survives a transaction expiring and a new one taking its place.
    metadata = fields.Json(string='Metadata')

    # Payments
    payment_ids = fields.One2many('profile.payment', 'user_profile_id', string='Payments')
    payment_method_id = fields.Many2one(
        'isd_payment.method', string='Payment Method',
        compute='_compute_payment_method_id', store=True, index=True,
        help='Payment method of the latest payment that was not cancelled')
    isd_transaction_id = fields.Many2one(
        'isd_payment.transaction', string='Transaction',
        compute='_compute_payment_method_id', store=True, readonly=True,
        help='Payment transaction being paid, or the one that was paid')

    # create_date is stored in UTC, which makes a plain domain on it select the
    # wrong day for anyone east of Greenwich. This is the same date read in the
    # user timezone, so the Today / Yesterday filters mean what they say.
    create_date_local = fields.Date(
        string='Created On', compute='_compute_create_date_local',
        search='_search_create_date_local')

    checkout_state = fields.Selection([
        ('new', 'Not checked out'),
        ('retry', 'Waiting for payment'),
        ('done', 'Paid'),
        ('closed', 'Closed'),
    ], compute='_compute_checkout_state',
        help='Drives the Checkout / Re-checkout buttons')

    @api.depends('create_date')
    def _compute_create_date_local(self):
        for record in self:
            record.create_date_local = fields.Datetime.context_timestamp(
                record, record.create_date).date() if record.create_date else False

    def _timezone(self):
        return pytz.timezone(
            self.env.context.get('tz') or self.env.user.tz or 'UTC')

    def _search_create_date_local(self, operator, value):
        """Turn a local calendar day into the UTC window it really covers"""
        tz = self._timezone()

        def boundary(day, end_of_day=False):
            naive = datetime.combine(day, time.max if end_of_day else time.min)
            return fields.Datetime.to_string(
                tz.localize(naive).astimezone(pytz.utc).replace(tzinfo=None))

        # Odoo 19 hands '=' / '!=' over as 'in' / 'not in' with a set of days
        if operator in ('in', 'not in'):
            windows = [['&'] + self._search_create_date_local('=', day) for day in value]
            domain = ['|'] * (len(windows) - 1) + [term for window in windows for term in window] \
                if windows else [('id', '=', False)]
            return domain if operator == 'in' else ['!'] + domain
        day = fields.Date.to_date(value)
        if operator == '=':
            return [('create_date', '>=', boundary(day)),
                    ('create_date', '<=', boundary(day, end_of_day=True))]
        if operator in ('>=', '>'):
            return [('create_date', operator, boundary(day, end_of_day=(operator == '>')))]
        if operator in ('<=', '<'):
            return [('create_date', operator, boundary(day, end_of_day=(operator == '<=')))]
        raise ValidationError(
            _("Operator %s is not supported on the creation date filter.") % operator)

    @api.model
    def _group_expand_state(self, values, domain):
        """Order the Stage groups as declared instead of alphabetically by value"""
        order = [key for key, _label in self._fields['state'].selection]
        # Keep Receipted and Invoiced out of the groups unless the setting is on,
        # but never drop one when orders already sit in it
        if not self._invoiced_stage_enabled():
            order = [key for key in order
                     if key not in ('receipted', 'invoiced') or key in (values or [])]
        if not values:
            return order
        return [key for key in order if key in values]

    @api.model
    def _invoiced_stage_enabled(self):
        """Whether the Invoiced stage is enabled in Profile Management settings"""
        value = self.env['ir.config_parameter'].sudo().get_param(
            'isd_profile_management.pm_enable_invoiced_stage', 'False')
        return str(value).lower() in ('true', '1')

    @api.depends('state', 'invoice_move_ref')
    def _compute_show_invoiced_stage(self):
        enabled = self._invoiced_stage_enabled()
        receipts = self._receipt_enabled()
        for record in self:
            record.show_invoiced_stage = enabled
            record.can_create_invoice = (receipts and record.state == 'completed'
                                         and not record.invoice_move_ref)

    @api.model
    def _receipt_enabled(self):
        """Orders can get a receipt: the Invoiced stage is on and Invoicing is installed"""
        return 'account.move' in self.env and self._invoiced_stage_enabled()

    @api.model
    def _auto_invoice_enabled(self):
        """Auto Create Invoice is on, the Invoiced stage too, and Invoicing is installed"""
        get = self.env['ir.config_parameter'].sudo().get_param
        return (self._receipt_enabled()
                and get('isd_profile_management.pm_auto_create_invoice', 'False') == 'True')

    @api.depends('payment_ids.payment_method_id', 'payment_ids.state',
                 'payment_ids.isd_transaction_id', 'payment_ids.transaction_id')
    def _compute_payment_method_id(self):
        for record in self:
            # A re-checkout cancels the previous payment, so the one that counts
            # is the latest still alive
            live_payments = record.payment_ids.filtered(
                lambda p: p.state != 'cancelled')
            latest = (live_payments or record.payment_ids).sorted('id')[-1:]
            record.payment_method_id = latest.payment_method_id

            isd_tx = latest.isd_transaction_id
            if not isd_tx and latest.transaction_id:
                # The link is empty when isd_payment created the transaction in its
                # own request, so fall back to the code both records share
                isd_tx = self.env['isd_payment.transaction'].sudo().search(
                    [('transaction_id', '=', latest.transaction_id)], limit=1)
            record.isd_transaction_id = isd_tx

    @api.depends('state', 'payment_status', 'payment_ids.state',
                 'payment_ids.isd_transaction_id.status')
    def _compute_checkout_state(self):
        for record in self:
            if record.state == 'cancelled':
                # Nothing left to collect on an order nobody will deliver
                record.checkout_state = 'closed'
                continue
            confirmed = record.payment_ids.filtered(
                lambda p: p.state == 'confirmed'
                or p.isd_transaction_id.status == 'confirmed')
            if record.payment_status == 'paid' or confirmed:
                record.checkout_state = 'done'
            elif record.payment_ids.filtered(lambda p: p.state != 'cancelled'):
                record.checkout_state = 'retry'
            else:
                record.checkout_state = 'new'

    @api.depends('payment_status')
    def _compute_payment_status_no_half(self):
        for record in self:
            record.payment_status_no_half = (
                record.payment_status if record.payment_status != 'half_paid'
                else False)

    def _inverse_payment_status_no_half(self):
        for record in self:
            if record.payment_status_no_half:
                record.payment_status = record.payment_status_no_half

    def _is_payment_admin(self):
        """Who is allowed to walk a payment status back, or re-price a paid order."""
        return self.env.user.has_group('isd_profile_management.group_profile_admin')

    def _check_payment_status_move(self, new_status):
        """Refuse a step down the ladder for anyone but an admin."""
        if self.env.context.get('isd_payment_recompute') or self._is_payment_admin():
            return
        rank = self._PAYMENT_STATUS_RANK
        for record in self:
            if rank.get(new_status, 0) >= rank.get(record.payment_status, 0):
                continue
            raise ValidationError(_(
                "Order %(order)s is already %(current)s. Payment status cannot "
                "be moved back - ask an administrator if the money really has "
                "to be reopened."
            ) % {
                'order': record.name or '',
                'current': dict(record._fields['payment_status'].selection).get(
                    record.payment_status, record.payment_status),
            })

    def _check_price_editable(self):
        """A price may still move while the money is not all in."""
        if self._is_payment_admin():
            return
        for record in self:
            if record.payment_status in ('paid', 'returned'):
                raise ValidationError(_(
                    "Order %s is already paid, so its price can no longer be "
                    "adjusted. Ask an administrator if it really has to change."
                ) % (record.name or ''))

    def write(self, vals):
        new_status = vals.get('payment_status')
        if new_status:
            self._check_payment_status_move(new_status)
        if 'locked_cost' in vals:
            self._check_price_editable()

        # Which orders this write actually moves to paid. Read before super(),
        # because afterwards every one of them reads as paid and an order that
        # was already paid would be handed a second payment for the difference.
        becoming_paid = self.browse()
        if new_status == 'paid' and not self.env.context.get('isd_skip_cash_confirm'):
            becoming_paid = self.filtered(lambda r: r.payment_status != 'paid')

        # Read before super(), while total_cost still holds the old price: what is
        # waiting to be paid can only be adjusted against what it was asked for.
        remaining_before = {}
        if 'locked_cost' in vals:
            remaining_before = {
                record.id: record._remaining_to_charge() for record in self}

        becoming_completed = self.browse()
        if (vals.get('state') == 'completed' and self._auto_invoice_enabled()
                and not self.env.context.get('isd_revert_to_complete')):
            becoming_completed = self.filtered(lambda r: r.state != 'completed')

        res = super().write(vals)

        if becoming_paid:
            becoming_paid._confirm_open_payments_on_paid()
        if remaining_before:
            self._sync_open_payments_to_price(remaining_before)
        if becoming_completed:
            becoming_completed._auto_create_invoices()
        return res

    @api.model
    def _format_amount(self, amount):
        """An amount as a customer reads it in an email, in the package currency.

        Not _format_currency: that one shortens for cards on screen (1.5Mđ),
        and a receipt wants the whole figure. VND keeps exactly what these
        emails have always printed; USD gets the cents a dollar price has.
        """
        currency = self.env['ir.config_parameter'].sudo().get_param(
            'isd_profile_management.pm_currency', 'vnd')
        amount = amount or 0.0
        if currency == 'usd':
            return f"${amount:,.2f}"
        return f"{amount:,.0f} VND"

    def _remaining_to_charge(self):
        """What is still owed, counting only money actually confirmed.

        remaining_amount answers a different question: it trusts payment_status,
        so an order flagged paid by hand reads as nothing owed even with no
        payment behind it. Here only confirmed payments count.
        """
        self.ensure_one()
        confirmed = sum(
            self.payment_ids.filtered(lambda p: p.state == 'confirmed').mapped('amount'))
        return (self.total_cost or 0.0) - confirmed

    def _sync_open_payments_to_price(self, remaining_before):
        """Carry a hand-adjusted price through to the payment still waiting.

        Confirmed payments are left alone: that money already arrived for the
        old price, and the adjustment only changes what is still owed.

        The waiting payment is re-priced where its provider can follow, which
        is isd_payment's call, not ours. Where it cannot - an ACB QR issued by
        the bank, a PayPal order already approved - the amount is baked into
        what the customer is holding, so the payment is cancelled rather than
        left disagreeing with it, and the next checkout asks for the new price.
        """
        for order in self:
            open_payments = order.payment_ids.filtered(
                lambda p: p.state in ('draft', 'pending'))
            if not open_payments:
                continue

            remaining = order._remaining_to_charge()
            if remaining <= 0:
                order._cancel_open_payments()
                order._post_price_change(_(
                    "Price adjusted: the order is already covered, so the "
                    "payment still waiting was cancelled."))
                continue

            # A re-checkout cancels the previous attempt, so one open payment is
            # the normal case. Several means something unusual, and splitting a
            # new total between them is not a decision the price box can make.
            if len(open_payments) > 1:
                order._cancel_open_payments()
                order._post_price_change(_(
                    "Price adjusted: more than one payment was waiting, so all "
                    "of them were cancelled. The customer checks out again."))
                continue

            payment = open_payments
            isd_tx = payment.isd_transaction_id
            if not isd_tx and payment.transaction_id:
                isd_tx = self.env['isd_payment.transaction'].sudo().search(
                    [('transaction_id', '=', payment.transaction_id)], limit=1)

            # Keep a half payment a half payment, now of the new remainder
            before = remaining_before.get(order.id) or 0.0
            was_half = before > 0 and 0.4 <= (payment.amount / before) <= 0.6
            new_amount = round(remaining / 2 if was_half else remaining, 2)
            if new_amount <= 0:
                continue

            if isd_tx and isd_tx.status not in ('confirmed', 'cancelled'):
                method = payment.payment_method_id or isd_tx.payment_method_id
                converted = self.env['profile.payment']._convert_payment_amount(
                    method, amount=new_amount)
                # Only the provider knows whether its transaction can still be
                # re-priced. Older isd_payment cannot answer, so it is a no.
                repriced = hasattr(isd_tx, 'change_amount') and isd_tx.sudo().change_amount(
                    converted['charge_amount'])
                if not repriced:
                    order._cancel_open_payments()
                    order._post_price_change(_(
                        "Price adjusted: the payment already issued could not be "
                        "changed to the new amount, so it was cancelled. The "
                        "customer checks out again."))
                    continue

            payment.write({'amount': new_amount})
            order._post_price_change(_(
                "Price adjusted: the payment still waiting now asks for "
                "%(amount)s."
            ) % {'amount': new_amount})

    def _post_price_change(self, body):
        """Say in the chatter what the price change did to the payments."""
        self.ensure_one()
        try:
            self.message_post(body=body)
        except Exception:
            _logger.info("Price change on order %s: %s", self.name or self.id, body)

    def _confirm_open_payments_on_paid(self):
        """Confirm whatever is waiting once the order is marked paid by hand.

        Staff often see the money arrive when the gateway never told us. Confirming
        the payment already on the order keeps the method the customer really used;
        only an order that never went through checkout gets a cash payment created.
        """
        for record in self:
            open_payments = record.payment_ids.filtered(
                lambda p: p.state in ('draft', 'pending'))
            if not open_payments:
                # Order marked as paid without going through checkout (manual order)
                open_payments = record._create_cash_payment_for_manual_order()

            for payment in open_payments:
                isd_tx = payment.isd_transaction_id
                if not isd_tx and payment.transaction_id:
                    # The transaction is created by the isd_payment API in its own
                    # request, so it may not have been visible when the payment was saved
                    isd_tx = self.env['isd_payment.transaction'].sudo().search([
                        ('transaction_id', '=', payment.transaction_id),
                    ], limit=1)
                    if isd_tx:
                        payment.isd_transaction_id = isd_tx.id

                if isd_tx and isd_tx.status != 'confirmed':
                    isd_tx.sudo().mark_as_confirmed_manually(
                        confirmed_by=self.env.user,
                        reason=_("Order %s marked as paid") % (record.name or ''))
                payment.with_context(isd_skip_cash_confirm=True).action_confirm()

    @api.model
    def claim_gift_product(self, product_id):
        """Take a child out of circulation for the order being created.

        Returns (ok, product). `ok` is False when the child is gone, or was
        never there. `product` is the record when there is one, so the caller
        can read the name and the note it should trust over anything the
        browser sent; it is empty where isd_products is not installed.

        The row is locked first: two customers pressing at the same moment
        would otherwise both read it as available and both be told yes.

        isd_products is deliberately not a dependency, so the model is asked
        for rather than imported; a site without it reserves nothing.
        """
        if 'isd.product' not in self.env:
            return True, self.env['user.profile'].browse()

        Product = self.env['isd.product'].sudo()
        try:
            product_id = int(product_id)
        except (TypeError, ValueError):
            _logger.warning("Gift product_id is not a number: %r", product_id)
            return False, Product.browse()

        product = Product.browse(product_id).exists()
        if not product:
            _logger.warning("Gift product %s does not exist", product_id)
            return False, Product.browse()

        # FOR UPDATE makes the second caller wait here, then read the value the
        # first one wrote, instead of racing it
        self.env.cr.execute(
            "SELECT is_visible FROM isd_product WHERE id = %s FOR UPDATE", (product.id,))
        row = self.env.cr.fetchone()
        if not row or not row[0]:
            _logger.info("Gift product %s was already taken", product_id)
            return False, product

        product.is_visible = False
        _logger.info("Gift product %s reserved for a new order", product_id)
        return True, product

    def release_gift_product(self):
        """Put the child back on offer, because this order is going nowhere.

        The mirror of claim_gift_product, and the reason cancelling an order has
        to be one step: releasing the child while leaving the order alive would
        let a second customer pay for the same child the first one still holds a
        payment link for.
        """
        if 'isd.product' not in self.env:
            return

        for record in self:
            gift = (record.metadata or {}).get('gift')
            product_id = gift.get('product_id') if isinstance(gift, dict) else None
            if not product_id:
                continue
            try:
                product_id = int(product_id)
            except (TypeError, ValueError):
                continue

            product = self.env['isd.product'].sudo().browse(product_id).exists()
            if not product or product.is_visible:
                continue

            product.is_visible = True
            _logger.info(
                "Order %s cancelled: put product %s back on offer",
                record.name, product_id)

    def _get_cash_payment_method(self):
        """Cash method the package accepts, else any active one.

        The fallback matters: an order can be marked paid by hand even when the
        package never offered cash, and the money still has to land somewhere.
        """
        methods = self.profile_id.payment_method_ids.sudo().filtered(
            lambda m: m.exists() and m.active and m.payment_provider == 'cash'
        )
        if methods:
            return methods[0]
        return self.env['isd_payment.method'].sudo().search(
            [('payment_provider', '=', 'cash'), ('active', '=', True)], limit=1
        )

    def _create_cash_payment_for_manual_order(self):
        """Create a cash transaction for an order marked as paid without going through checkout"""
        self.ensure_one()
        Payment = self.env['profile.payment']
        confirmed_amount = sum(
            self.payment_ids.filtered(lambda p: p.state == 'confirmed').mapped('amount')
        )
        amount = (self.total_cost or 0.0) - confirmed_amount
        if amount <= 0:
            return Payment

        method = self._get_cash_payment_method()
        if not method:
            self.message_post(body=_(
                "Marked as paid, but no active Cash payment method exists, "
                "so no payment transaction was created."))
            return Payment

        Transaction = self.env['isd_payment.transaction'].sudo()
        transaction_id = Transaction.generate_transaction_id(method.prefix)
        isd_tx = Transaction.create({
            'payment_method_id': method.id,
            'transaction_id': transaction_id,
            'amount': amount,
            'description': _("Cash payment - %s") % (self.name or ''),
            'branch': self.profile_id.name or '',
            'status': 'pending',
        })
        return Payment.create({
            'user_profile_id': self.id,
            'partner_id': self.partner_id.id if self.partner_id else False,
            'amount': amount,
            'step_ids': [(6, 0, self.user_step_ids.filtered('is_selected').ids)],
            'state': 'pending',
            'transaction_id': transaction_id,
            'payment_method_id': method.id,
            'isd_transaction_id': isd_tx.id,
        })

    @api.depends('partner_id', 'profile_id')
    def _compute_name(self):
        for record in self:
            contact_name = record.partner_id.name if record.partner_id else None
            if contact_name and record.profile_id:
                record.name = f"{contact_name} - {record.profile_id.name}"
            else:
                record.name = "New Assignment"

    @api.depends('user_step_ids.state')
    def _compute_progress(self):
        for record in self:
            if record.user_step_ids:
                completed_steps = record.user_step_ids.filtered(
                    lambda s: s.state == 'completed')
                record.progress_percentage = (
                    len(completed_steps) / len(record.user_step_ids)) * 100
            else:
                record.progress_percentage = 0.0

    @api.depends('locked_cost', 'user_step_ids.is_selected', 'user_step_ids.cost', 'profile_id.package_cost', 'profile_id.use_promotional_price', 'profile_id.promotional_cost', 'payment_status')
    def _compute_costs(self):
        for record in self:
            if record.locked_cost:
                record.total_cost = record.locked_cost
            else:
                selected_steps = record.user_step_ids.filtered('is_selected')
                if record.profile_id and record.profile_id.use_promotional_price:
                    record.total_cost = record.profile_id.promotional_cost
                else:
                    package_cost = record.profile_id.package_cost if record.profile_id else 0.0
                    record.total_cost = sum(selected_steps.mapped('cost')) + package_cost

            # paid_amount: combine payment records + payment_status override
            # First, get actual paid from confirmed payments
            confirmed_payments = self.env['profile.payment'].search([
                ('user_profile_id', '=', record.id),
                ('state', '=', 'confirmed'),
            ])
            from_payments = sum(confirmed_payments.mapped('amount'))

            # Then, get expected amount from payment_status
            if record.payment_status == 'paid':
                from_status = record.total_cost
            elif record.payment_status == 'half_paid':
                from_status = record.total_cost / 2
            else:
                # not_yet_paid or returned
                from_status = 0.0

            # Use the higher value: real payments or manager override
            record.paid_amount = max(from_payments, from_status)
            record.remaining_amount = record.total_cost - record.paid_amount

    @api.depends('user_step_ids.is_selected')
    def _compute_selected_steps(self):
        for record in self:
            record.selected_step_ids = record.user_step_ids.filtered(
                'is_selected')

    @api.onchange('profile_id')
    def _onchange_profile_id(self):
        if self.profile_id and not self._origin.id:
            steps = []
            for step in self.profile_id.step_ids.filtered(lambda s: s.state == 'active'):
                steps.append((0, 0, {
                    'step_id': step.id,
                    'state': 'not_started',
                    'is_selected': True,
                }))
            self.user_step_ids = steps

    @api.model_create_multi
    def create(self, vals_list):
        records = super(UserProfile, self).create(vals_list)
        if not self.env.context.get('skip_create_steps', False):
            for record in records:
                if not record.user_step_ids:
                    record._create_user_steps()
        return records

    def _create_user_steps(self):
        """Create user steps from profile steps"""
        for step in self.profile_id.step_ids.filtered(lambda s: s.state == 'active'):
            self.env['user.step'].create({
                'user_profile_id': self.id,
                'step_id': step.id,
            })

    def action_start_profile(self):
        """Start working on the profile"""
        self.write({
            'state': 'in_progress',
            'start_date': fields.Date.today(),
        })
        self.message_post(body=_("Profile started"))

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def _auto_start_if_new(self):
        """Auto transition from new to in_progress when a step is approved"""
        if self.state == 'new':
            self.write({
                'state': 'in_progress',
                'start_date': self.start_date or fields.Date.today(),
            })
            self.message_post(body=_("Profile auto-started: first step approved"))

    def action_show_result_popup(self):
        mandatory_steps = self.user_step_ids.filtered(
            lambda s: s.step_id.is_mandatory and s.is_selected)
        incomplete_steps = mandatory_steps.filtered(
            lambda s: s.state != 'completed')

        if incomplete_steps:
            raise ValidationError(
                _("Cannot complete profile. The following mandatory steps are not completed: %s") %
                ', '.join(incomplete_steps.mapped('step_id.name'))
            )

        return {
            'type': 'ir.actions.act_window',
            'name': 'Đánh giá kết quả',
            'res_model': 'user.profile',
            'view_mode': 'form',
            'views': [(self.env.ref('isd_profile_management.view_profile_result_popup').id, 'form')],
            'res_id': self.id,
            'target': 'new',  # 'new' opens it as a modal popup
            'context': {
                'result': self.result,  # optional: pre-fill fields
                'form_view_initial_mode': 'edit',  # open in edit mode
            }
        }

    def action_complete_profile(self):
        """Mark profile as completed"""
        # Check if all mandatory steps are completed
        mandatory_steps = self.user_step_ids.filtered(
            lambda s: s.step_id.is_mandatory and s.is_selected)
        incomplete_steps = mandatory_steps.filtered(
            lambda s: s.state != 'completed')

        if incomplete_steps:
            raise ValidationError(
                _("Cannot complete profile. The following mandatory steps are not completed: %s") %
                ', '.join(incomplete_steps.mapped('step_id.name'))
            )

        self.write({
            'state': 'completed',
            'actual_completion_date': fields.Date.today(),
        })
        self.message_post(body=_("Profile completed"))

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def action_open_invoice_wizard(self):
        """Ask for the (optional) invoice details before moving to the Invoiced stage"""
        self.ensure_one()
        if not self._invoiced_stage_enabled():
            raise ValidationError(
                _("The Invoiced stage is disabled in Profile Management settings."))
        if self.state not in ('completed', 'receipted'):
            raise ValidationError(
                _("Only completed orders can be marked as invoiced."))

        return {
            'type': 'ir.actions.act_window',
            'name': _('Mark Invoiced'),
            'res_model': 'profile.invoice.wizard',
            'view_mode': 'form',
            'views': [(self.env.ref(
                'isd_profile_management.view_profile_invoice_wizard_form').id, 'form')],
            'target': 'new',
            'context': {'default_user_profile_id': self.id},
        }

    def action_mark_invoiced(self, invoice_number=None, invoice_date=None):
        """Move a completed order to the Invoiced stage, the final stage"""
        for record in self:
            if record.state not in ('completed', 'receipted'):
                raise ValidationError(
                    _("Only completed orders can be marked as invoiced."))

            vals = {'state': 'invoiced'}
            if invoice_number:
                vals['invoice_number'] = invoice_number
            if invoice_date:
                vals['invoice_date'] = invoice_date
            record.write(vals)

            if invoice_number:
                from markupsafe import escape
                record.message_post(
                    body=_("Order invoiced (invoice %s)") % escape(invoice_number))
            else:
                record.message_post(body=_("Order invoiced"))

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def action_revert_to_complete(self):
        """Admin-only: step an Invoiced order back to Completed, deleting its invoice.

        Suppresses Auto Create Invoice on this write, or the order would be
        invoiced again immediately - the whole point of reverting is to fix
        something first and invoice again later, by hand or on the next
        legitimate 'completed' transition.
        """
        if not self._is_payment_admin():
            raise ValidationError(_(
                "Only an administrator can revert an invoiced order back to Completed."))
        for record in self:
            if record.state not in ('receipted', 'invoiced'):
                raise ValidationError(_("Only receipted or invoiced orders can be reverted to Completed."))
            previous = dict(record._fields['state']._description_selection(record.env))[record.state]
            record._delete_invoice()
            record.with_context(isd_revert_to_complete=True).write({
                'state': 'completed',
                'invoice_number': False,
                'invoice_date': False,
            })
            record.message_post(body=_("Order reverted from %s back to Completed") % previous)

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def _delete_invoice(self):
        """Delete the account.move Auto Create Invoice made for this order, if any."""
        self.ensure_one()
        if self.invoice_move_ref and 'account.move' in self.env:
            move = self.env['account.move'].sudo().browse(self.invoice_move_ref)
            if move.exists():
                if move.state != 'draft':
                    move.button_draft()
                move.unlink()
        self.invoice_move_ref = False

    # ------------------------------------------------------------ auto invoice
    def _invoice_values(self):
        """The customer invoice of one order: one line, the order price, no tax on top"""
        self.ensure_one()
        label = self.profile_id.name or _('Order')
        if self.order_code:
            label = '%s - %s' % (label, self.order_code)
        return {
            'move_type': 'out_invoice',
            'partner_id': self.partner_id.id,
            'currency_id': (self.currency_id or self.env.company.currency_id).id,
            'invoice_date': fields.Date.context_today(self),
            'invoice_origin': self.order_code or self.name,
            'ref': self.order_code or False,
            'invoice_line_ids': [(0, 0, {
                'name': label,
                'quantity': 1,
                'price_unit': self.total_cost,
                'tax_ids': [(6, 0, [])],
            })],
        }

    def _auto_invoice_create_move(self):
        """Create the draft invoice of one order. Other modules may make it
        another way (from a Sale Order, for one) and return it here."""
        self.ensure_one()
        return self.env['account.move'].sudo().create(self._invoice_values())

    def _auto_create_invoices(self):
        """Make the receipt of each completed order: create and confirm its
        customer invoice in Invoicing and move the order to Receipted.

        The order is linked and Receipted before the invoice is confirmed, so an
        e-invoice module that signs on confirm finds it and moves it on to
        Invoiced (see _on_invoice_event).

        A failure is posted on the order and leaves it Completed: completing
        an order must never fail because of accounting. The Make Receipt button
        tries again.
        """
        if 'account.move' not in self.env:
            return
        from markupsafe import Markup, escape
        for order in self:
            if order.state != 'completed' or order.invoice_move_ref:
                continue
            if not order.partner_id:
                order.message_post(body=_("No receipt made: the order has no customer."))
                continue
            if not order.total_cost:
                order.message_post(body=_("No receipt made: the order total is zero."))
                continue
            try:
                with self.env.cr.savepoint():
                    move = order._auto_invoice_create_move()
                    order.write({
                        'invoice_move_ref': move.id,
                        'invoice_date': move.invoice_date,
                        'state': 'receipted',
                    })
                    if move.state == 'draft':
                        move.action_post()
                    order.message_post(body=_("Receipt made: invoice %s created in Invoicing.")
                                       % escape(move.name or move.display_name))
            except Exception as error:
                _logger.exception('isd_profile_management: could not make the receipt of order %s',
                                  order.order_code)
                order.message_post(body=Markup('%s<br/>%s') % (
                    _("The receipt could not be made:"), escape(str(error))))

    def action_create_invoice(self):
        """Make Receipt: create the customer invoice of a completed order"""
        if not self._receipt_enabled():
            raise ValidationError(_(
                "Turn on the Invoiced stage in Profile Management settings and install "
                "the Invoicing app to make receipts."))
        self._auto_create_invoices()
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    @api.model
    def _on_invoice_event(self, move, event, invoice_number=None, invoice_date=None):
        """Called by an e-invoice module (isd_invoice) about the invoice of orders.

        event 'signed': the e-invoice is signed, the order goes to Invoiced.
        event 'deleted': the e-invoice was deleted, the order loses its invoice
        and is cancelled. The caller deletes the invoice itself.
        """
        from markupsafe import escape
        orders = self.sudo().search([('invoice_move_ref', 'in', move.ids)])
        for order in orders:
            if event == 'signed':
                if order.state not in ('completed', 'receipted'):
                    continue
                vals = {'state': 'invoiced'}
                if invoice_number:
                    vals['invoice_number'] = invoice_number
                if invoice_date:
                    vals['invoice_date'] = invoice_date
                order.write(vals)
                order.message_post(body=_("E-invoice %s signed: order invoiced.")
                                   % escape(invoice_number or move.display_name))
            elif event == 'deleted':
                order.write({
                    'invoice_move_ref': False,
                    'invoice_number': False,
                    'invoice_date': False,
                    'state': 'cancelled',
                })
                order.message_post(body=_("The e-invoice of this order was deleted: "
                                          "invoice %s removed and order cancelled.")
                                   % escape(move.name or move.display_name))
        return orders

    def action_view_invoice(self):
        self.ensure_one()
        if not self.invoice_move_ref or 'account.move' not in self.env:
            raise ValidationError(_("This order has no invoice."))
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'account.move',
            'res_id': self.invoice_move_ref,
            'view_mode': 'form',
            'views': [(False, 'form')],
        }

    def action_cancel_profile(self):
        """Cancel the profile"""
        self.write({'state': 'cancelled'})
        self.user_step_ids.write({'state': 'cancelled'})
        self.message_post(body=_("Profile cancelled"))

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def action_view_payments(self):
        """View payments for this profile"""
        return {
            'type': 'ir.actions.act_window',
            'name': _('Payments'),
            'res_model': 'profile.payment',
            'view_mode': 'list,form',
            'domain': [('user_profile_id', '=', self.id)],
            'context': {
                'default_user_profile_id': self.id,
                'default_partner_id': self.partner_id.id if self.partner_id else False,
            },
        }

    def action_mark_paid(self):
        """Manager marks the payment status as paid"""
        self.write({'payment_status': 'paid'})
        self.message_post(
            body=_("Payment marked as paid by %s") % self.env.user.name)

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def action_mark_returned(self):
        """Manager marks the payment status as returned"""
        self.write({'payment_status': 'returned'})
        self.message_post(
            body=_("Payment marked as returned by %s") % self.env.user.name)

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def action_set_pending(self):
        """Manager sets profile to pending status"""
        if self.state != 'in_progress':
            raise ValidationError(
                _("Can only set status to pending from in progress state."))

        self.write({'state': 'pending'})
        self.message_post(
            body=_("Status set to pending by manager %s") % self.env.user.name)

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def action_resume_progress(self):
        """Manager resumes profile from pending to in_progress"""
        if self.state != 'pending':
            raise ValidationError(
                _("Can only resume progress from pending state."))

        self.write({'state': 'in_progress'})
        self.message_post(
            body=_("Progress resumed by manager %s") % self.env.user.name)

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def action_get_quote(self):
        """Generate an order for the profile"""
        if self.state != 'in_progress':
            raise ValidationError(
                _("Please confirm the profile first before getting an order."))

        selected_steps = self.user_step_ids.filtered('is_selected')

        if not selected_steps:
            raise ValidationError(_("No steps selected for order."))

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Order Generated'),
                'message': _('Total: %s for %s steps. Use "Make Payment" to proceed.') % (self.total_cost, len(selected_steps)),
                'type': 'success',
            }
        }

    def action_checkout_payment(self, payment_method_id, half_payment=False):
        """Unified checkout action that calls isd_payment REST API to create a payment.

        Args:
            payment_method_id (int): ID of the isd_payment.method record to use.
            half_payment (bool): If True, pay 50% of the remaining amount.

        Returns:
            Odoo action dict — either act_url (redirect) or act_window (QR wizard).
        """
        if self.state == 'cancelled':
            raise ValidationError(
                _("This order is cancelled and cannot be paid."))

        if self.payment_status == 'paid':
            raise ValidationError(
                _("This profile is already fully paid."))

        action_id = self.env.ref(
            'isd_profile_management.action_my_profiles').id

        selected_steps = self.user_step_ids.filtered('is_selected')

        if not selected_steps:
            raise ValidationError(_("No steps selected for payment."))

        # total_cost already is the package or promotional price, and the price a
        # manager typed into Adjust Price wins over both. Recomputing it from the
        # steps here would quietly charge the unadjusted amount.
        remaining = self._remaining_to_charge()

        if remaining <= 0:
            raise ValidationError(_("No remaining amount to pay."))

        if half_payment and not self.profile_id.allow_half_payment:
            raise ValidationError(_(
                "This package is paid in full, not in halves."))

        total_amount = remaining / 2 if half_payment else remaining

        payment_method = self.env['isd_payment.method'].browse(payment_method_id)
        if not payment_method.exists():
            raise ValidationError(_("Payment method not found."))

        # A test package must never reach a live gateway, whoever calls this
        self.env['payment.method.select.wizard']._check_method_for_package(
            self.profile_id, payment_method)

        # The package is priced in the currency from settings, the gateway charges
        # in its own. Converting here, and saying so, is what stops the amount
        # being converted a second time on the other side.
        converted = self.env['profile.payment']._convert_payment_amount(
            payment_method, amount=total_amount)
        charge_amount = converted['charge_amount']

        # Call isd_payment REST API to create the payment. The endpoint is a JSON-RPC
        # route: arguments go inside "params" and the payload comes back under "result".
        base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url')
        try:
            response = http_requests.post(
                f"{base_url}/api/payment/{payment_method_id}/create",
                json={
                    "jsonrpc": "2.0",
                    "method": "call",
                    "params": {
                        "amount": charge_amount,
                        "amount_currency": converted['charge_currency'],
                        "description": f"Profile Payment - {self.name}",
                        "branch": self.profile_id.name or '',
                    },
                },
                timeout=30,
            )
            response.raise_for_status()
        except http_requests.exceptions.RequestException as e:
            raise ValidationError(
                _("Could not reach payment service. Please try again later. Error: %s") % e)

        body = response.json()
        if body.get('error'):
            raise ValidationError(
                _("Payment service error: %s") % body['error'].get('message', body['error']))

        result = body.get('result') or {}
        if not result.get('success'):
            raise ValidationError(result.get('error') or _('Payment creation failed'))

        data = result['data']
        transaction_id = data['transaction_id']
        qr_url = data.get('qr_url')
        redirect_url = data.get('redirect_url')

        # Link to isd_payment.transaction record created by the API
        isd_tx = self.env['isd_payment.transaction'].sudo().search(
            [('transaction_id', '=', transaction_id)], limit=1)

        # The new transaction exists now, so the previous attempt can go. Doing it
        # here and not earlier keeps the old payment usable if the API call failed.
        self._cancel_open_payments()

        payment_vals = {
            'user_profile_id': self.id,
            'partner_id': self.partner_id.id if self.partner_id else False,
            'amount': total_amount,
            'step_ids': [(6, 0, selected_steps.ids)],
            'transaction_id': transaction_id,
            'payment_method_id': payment_method.id,
            'isd_transaction_id': isd_tx.id if isd_tx else False,
            'metadata': {"action_id": action_id},
        }
        wizard_vals = {
            'transaction_id': transaction_id,
            'amount': total_amount,
            'payment_method_name': payment_method.name or '',
            'order_link_text': self._build_order_link_text(
                self.order_code or transaction_id),
        }

        if payment_method.payment_provider == 'cash':
            # Nothing to scan: the money is collected by hand and confirmed when the
            # order is marked as paid
            self.env['profile.payment'].create(dict(payment_vals, state='pending'))
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Cash payment created'),
                    'message': _("Transaction %s is waiting. Mark the order as Paid once you collect the money.") % transaction_id,
                    'type': 'success',
                    'next': {'type': 'ir.actions.act_window_close'},
                },
            }

        if qr_url:
            # QR-based flow (e.g. SePay) — create profile payment in draft state
            self.env['profile.payment'].create(dict(payment_vals, state='draft'))

            try:
                img_response = http_requests.get(qr_url, timeout=10)
                img_response.raise_for_status()
                img = Image.open(io.BytesIO(img_response.content))
                resized_img = img.resize((400, 400))
                buffer = io.BytesIO()
                resized_img.save(buffer, format='PNG')
                wizard_vals['qr_image'] = base64.b64encode(buffer.getvalue()).decode('ascii')
            except http_requests.exceptions.RequestException as e:
                raise ValidationError(
                    _("Could not retrieve QR code. Please try again later. Error: %s") % e)

        elif redirect_url:
            # Staff shows the screen to the customer, so render the payment link as a
            # QR code instead of opening the provider page in the staff browser
            self.env['profile.payment'].create(dict(payment_vals, state='pending'))
            wizard_vals['qr_image'] = self._generate_payment_qr(redirect_url)

        else:
            raise ValidationError(_("Payment service returned no QR or redirect URL."))

        wizard = self.env['qr.popup.wizard'].create(wizard_vals)
        return {
            'type': 'ir.actions.act_window',
            'name': 'QR Checkout',
            'res_model': 'qr.popup.wizard',
            'view_mode': 'form',
            'view_id': self.env.ref('isd_profile_management.view_qr_code_checkout').id,
            'res_id': wizard.id,
            'target': 'new',
            'context': {'form_view_initial_mode': 'edit'},
        }

    def _build_order_link_text(self, order_code):
        """Link to the public order page, with the validity note, as one copyable block.

        Empty when no page is configured in settings, which hides the whole block.
        """
        base = (self.env['ir.config_parameter'].sudo().get_param(
            'isd_profile_management.pm_order_link', '') or '').strip()
        if not base or not order_code:
            return ''

        separator = '&' if '?' in base else '?'
        # Hardcoded Vietnamese: this block is copied and sent to the customer,
        # so it must not follow the language of the staff member who checks out
        return "%s%sorder=%s\nLink có thời hạn trong vòng 1 tiếng" % (
            base, separator, order_code)

    def _generate_payment_qr(self, url):
        """Render a payment link as a QR code image the customer can scan"""
        try:
            import qrcode
        except ImportError:
            _logger.warning("qrcode library not installed, showing the payment link only")
            return False
        qr = qrcode.QRCode(box_size=8, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        buffer = io.BytesIO()
        qr.make_image(fill_color="black", back_color="white").save(buffer, format='PNG')
        return base64.b64encode(buffer.getvalue()).decode('ascii')

    def _cancel_open_payments(self):
        """Drop the payments still waiting, so a re-checkout starts clean.

        Only ACB can revoke its QR on the provider side. Elsewhere the old QR or
        link keeps working, so cron_sync_cancelled_payments picks the money up if
        a customer pays it anyway.
        """
        self.ensure_one()
        open_payments = self.payment_ids.filtered(
            lambda p: p.state not in ('confirmed', 'cancelled'))

        for payment in open_payments:
            isd_tx = payment.isd_transaction_id
            if not isd_tx and payment.transaction_id:
                isd_tx = self.env['isd_payment.transaction'].sudo().search(
                    [('transaction_id', '=', payment.transaction_id)], limit=1)

            if isd_tx and isd_tx.status == 'confirmed':
                # Money arrived while the user was starting over: keep it
                payment.action_confirm()
                continue

            if isd_tx and isd_tx.status not in ('cancelled',):
                isd_tx.sudo().mark_as_cancelled(
                    reason=_("Replaced by a new checkout on order %s") % self.name)
            payment.action_cancel()

    def action_open_checkout_wizard(self):
        """Open wizard to select payment method and proceed to checkout."""
        self.ensure_one()
        if self.state == 'cancelled':
            raise ValidationError(_("This order is cancelled and cannot be paid."))
        if self.payment_status == 'paid':
            raise ValidationError(_("This profile is already fully paid."))

        Wizard = self.env['payment.method.select.wizard']
        # Fails here with a clear message instead of opening an empty dropdown
        Wizard._check_method_for_package(self.profile_id)
        wizard = Wizard.with_context(default_user_profile_id=self.id).create({
            'user_profile_id': self.id,
        })
        return {
            'type': 'ir.actions.act_window',
            'name': _('Select Payment Method'),
            'res_model': 'payment.method.select.wizard',
            'view_mode': 'form',
            'res_id': wizard.id,
            'target': 'new',
        }

    def action_make_payment(self):
        """Create a new payment"""
        selected_steps = self.user_step_ids.filtered('is_selected')

        if not selected_steps:
            raise ValidationError(_("No steps selected for payment."))

        total_amount = self.remaining_amount
        if total_amount <= 0:
            raise ValidationError(_("No remaining amount to pay."))

        payment = self.env['profile.payment'].create({
            'user_profile_id': self.id,
            'partner_id': self.partner_id.id if self.partner_id else False,
            'amount': total_amount,
            'step_ids': [(6, 0, selected_steps.ids)],
        })

        return {
            'type': 'ir.actions.act_window',
            'name': _('Make Payment'),
            'res_model': 'profile.payment',
            'res_id': payment.id,
            'view_mode': 'form',
            'target': 'current',
        }

    def _send_order_confirmation_email(self, payment=None):
        """Send order confirmation email using configured marketing template

        :param payment: optional profile.payment record the order code is read
            from. Falls back to the profile's most recent payment.
        """
        self.ensure_one()

        # Get email template from config
        template_id = int(self.env['ir.config_parameter'].sudo().get_param(
            'isd_profile_management.pm_email_order_template_id', 0
        ))

        if not template_id:
            _logger.warning("No order confirmation email template configured")
            return

        template = self.env['marketing.template'].browse(template_id)
        if not template.exists():
            _logger.warning("Configured order confirmation email template not found")
            return

        # Code the customer sees. The order's own code survives a re-checkout,
        # unlike a gateway transaction id, and exists even before any payment.
        if payment is None:
            payment = self.env['profile.payment'].search(
                [('user_profile_id', '=', self.id)], order='create_date desc', limit=1
            )
        order_code = self.order_code or ''
        if not order_code and payment:
            order_code = payment.transaction_id or payment.name or ''

        contact_name = self.partner_id.name or ''
        contact_email = self.partner_id.email or ''

        if not contact_email:
            _logger.warning("No email for order confirmation - skipping")
            return

        # Flat, always defined. A template digging into metadata itself raises
        # on every order that carries none, and the email is then never sent.
        gift = (self.metadata or {}).get('gift')
        gift_product_id = gift.get('product_id') if isinstance(gift, dict) else ''
        gift_product_id = str(gift_product_id or '')

        variables = {
            'order_code': order_code,
            'user_profile_id': str(self.id),
            'gift_product_id': gift_product_id,
            # Ready to paste after the order code: empty for an ordinary order,
            # so no dangling parameter is left behind
            'gift_param': ('&gift=%s' % gift_product_id) if gift_product_id else '',
            'gift_child_name': (gift.get('child_name') or '') if isinstance(gift, dict) else '',
            'profile_name': self.name or '',
            'user_name': contact_name,
            'user_email': contact_email,
            'package_name': self.profile_id.name or '',
            'total_cost': self._format_amount(self.total_cost),
            'paid_amount': self._format_amount(self.paid_amount),
            'remaining_amount': self._format_amount(self.remaining_amount),
            'state': self.state or '',
            'payment_status': self.payment_status or '',
            'assigned_date': fields.Datetime.to_string(self.assigned_date) if self.assigned_date else '',
        }

        try:
            template.send_email_via_api(contact_email, variables)
            _logger.info(f"Order confirmation email sent to {contact_email} for profile {self.name}")
        except Exception as e:
            _logger.error(f"Failed to send order confirmation email: {str(e)}")


class UserStep(models.Model):
    _name = 'user.step'
    _description = 'User Step'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'sequence, step_id'

    name = fields.Char(string='Step Name', related='step_id.name', store=True)
    sequence = fields.Integer(
        string='Sequence', related='step_id.sequence', store=True)

    # Relations
    user_profile_id = fields.Many2one(
        'user.profile', string='User Profile', required=True, ondelete='cascade')
    step_id = fields.Many2one(
        'profile.step', string='Step', required=True, ondelete='cascade')

    # Step Details
    cost = fields.Float(string='Cost', related='step_id.cost', store=True)
    description = fields.Text(string='Description',
                              related='step_id.description')
    instructions = fields.Html(
        string='Instructions', related='step_id.instructions')
    is_mandatory = fields.Boolean(
        string='Mandatory', related='step_id.is_mandatory')

    # Selection and Status
    is_selected = fields.Boolean(
        string='Selected', default=False, tracking=True)
    state = fields.Selection([
        ('not_started', 'Not Started'),
        ('in_progress', 'In Progress'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
        ('pending_approval', 'Pending Approval'),
    ], string='Status', default='not_started', tracking=True)

    # Payment
    payment_status = fields.Selection([
        ('not_paid', 'Not Paid'),
        ('pending', 'Pending'),
        ('paid', 'Paid'),
    ], string='Payment Status', default='not_paid', tracking=True)

    # Progress
    progress_notes = fields.Text(string='Progress Notes')
    start_datetime = fields.Datetime(string='Start Time')
    deadline = fields.Date(string='Deadline')
    completion_datetime = fields.Datetime(string='Complete Time', readonly=True)

    # Computed from profile
    is_advanced = fields.Boolean(string='Advanced', related='user_profile_id.profile_id.is_advanced', store=True)

    # Print / Shipping
    tracking_number = fields.Char(string='Tracking Number')
    barcode_value = fields.Char(string='Barcode Value')
    qrcode_value = fields.Char(string='QR Code Value')
    is_printable = fields.Boolean(related='step_id.is_printable', store=True)

    # Manager Updates
    manager_notes = fields.Text(string='Manager Notes')
    result = fields.Text(
        string='Result', help="Result or outcome of this step", default="", required=False)
    updated_by = fields.Many2one('res.users', string='Last Updated By')

    def action_select_step(self):
        """Select this step"""
        self.write({'is_selected': True})
        self.message_post(body=_("Step selected"))

    def action_deselect_step(self):
        """Deselect this step"""
        self.write({'is_selected': False, 'state': 'not_started'})
        self.message_post(body=_("Step deselected"))

    def action_start_step(self):
        """Start working on this step"""
        if not self.is_selected:
            raise ValidationError(
                _("Cannot start a step that is not selected."))

        self.write({
            'state': 'in_progress',
            'start_datetime': fields.Datetime.now(),
        })
        self.message_post(body=_("Step started"))

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def action_open_popup(self):
        return {
            'type': 'ir.actions.act_window',
            'name': 'Kết quả',
            'res_model': 'user.step',
            'view_mode': 'form',
            'views': [(self.env.ref('isd_profile_management.view_step_result_popup').id, 'form')],
            'res_id': self.id,
            'target': 'new',  # 'new' opens it as a modal popup
            'context': {
                'result': self.result,  # optional: pre-fill fields
                'form_view_initial_mode': 'edit',  # open in edit mode
            }
        }

    def action_show_result(self):
        return {
            'type': 'ir.actions.act_window',
            'name': 'Kết quả',
            'res_model': 'user.step',
            'view_mode': 'form',
            'views': [(self.env.ref('isd_profile_management.view_step_result_popup').id, 'form')],
            'res_id': self.id,
            'target': 'new',  # 'new' opens it as a modal popup
            'context': {
                'result': self.result,  # optional: pre-fill fields
                'form_view_initial_mode': 'readonly',  # open in view mode
                'show_confirm_button': 'false',  # hide confirm button
            }
        }

    def action_complete_step(self):
        """Mark step as completed (requires manager approval) — Advanced flow only"""
        self.write({
            'state': 'pending_approval',
            'completion_datetime': fields.Datetime.now(),
        })
        self.message_post(body=_("Step completion submitted for approval"))

        # Notify manager
        self._notify_manager_completion()

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def action_approve_completion(self):
        """Manager approves step completion — used by both Advanced (via popup) and Simple flow (via popup)"""
        self.write({
            'state': 'completed',
            'completion_datetime': fields.Datetime.now(),
            'updated_by': self.env.user.id,
            'result': self.result,
        })
        self.message_post(
            body=_("Step completion approved by %s") % self.env.user.name)

        # Auto start profile if still in 'new' state
        self.user_profile_id._auto_start_if_new()

        self._check_auto_complete_profile()

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def action_reject_completion(self):
        """Manager rejects step completion — Advanced flow only"""
        self.write({
            'state': 'in_progress',
            'updated_by': self.env.user.id,
        })
        self.message_post(
            body=_("Step completion rejected by %s") % self.env.user.name)

        return {
            'type': 'ir.actions.client',
            'tag': 'reload',
        }

    def action_simple_approve(self):
        """Open approve popup for Simple flow (not_started → popup note → completed)"""
        return {
            'type': 'ir.actions.act_window',
            'name': 'Kết quả',
            'res_model': 'user.step',
            'view_mode': 'form',
            'views': [(self.env.ref('isd_profile_management.view_step_result_popup').id, 'form')],
            'res_id': self.id,
            'target': 'new',
            'context': {
                'result': self.result,
                'form_view_initial_mode': 'edit',
            }
        }

    def action_open_print_wizard(self):
        """Open print label dialog via JS client action"""
        if not self.step_id.is_printable:
            raise ValidationError(_("This step is not configured for printing."))
        return {
            'type': 'ir.actions.client',
            'tag': 'isd_print_label',
            'params': {
                'step_id': self.id,
                'step_name': self.step_id.name or '',
                'print_barcode': self.step_id.print_barcode,
                'print_qrcode': self.step_id.print_qrcode,
                'barcode_value': self.barcode_value or '',
                'qrcode_value': self.qrcode_value or '',
            },
        }

    def action_print_label(self, barcode_value=None, qrcode_value=None):
        """Save barcode/QR code values and return print data for JS rendering"""
        self.ensure_one()
        step = self.step_id
        if not step.is_printable:
            raise ValidationError(_("This step is not configured for printing."))

        barcode_value = (barcode_value or '').strip() if step.print_barcode else ''
        qrcode_value = (qrcode_value or '').strip() if step.print_qrcode else ''
        if step.print_barcode and not barcode_value:
            raise ValidationError(_("Please enter the barcode value."))
        if step.print_qrcode and not qrcode_value:
            raise ValidationError(_("Please enter the QR code value."))

        vals = {}
        if step.print_barcode:
            vals['barcode_value'] = barcode_value
        if step.print_qrcode:
            vals['qrcode_value'] = qrcode_value
        if barcode_value or qrcode_value:
            vals['tracking_number'] = barcode_value or qrcode_value
        if vals:
            self.write(vals)

        data = self._get_print_data()
        barcode_img = self._generate_code_image(barcode_value, 'barcode') if barcode_value else ''
        qrcode_img = self._generate_code_image(qrcode_value, 'qrcode') if qrcode_value else ''
        data.update({
            'barcode': barcode_img,
            'qrcode': qrcode_img,
            # {{code}} predates multi-code support; keep it working for existing templates
            'code': barcode_img or qrcode_img,
        })
        return {
            'template': step.print_template or '',
            'width': step.print_width or 100,
            'height': step.print_height or 60,
            'data': data,
        }

    def _generate_code_image(self, value, code_type):
        """Generate barcode or QR code as an HTML img tag with base64 data"""
        from markupsafe import escape
        buf = io.BytesIO()
        fallback = '<div style="font-family:monospace;font-size:14px;">%s</div>' % escape(value)
        if code_type == 'qrcode':
            try:
                import qrcode
            except ImportError:
                _logger.warning("qrcode library not installed, using fallback")
                return fallback
            qr = qrcode.QRCode(version=1, box_size=6, border=2)
            qr.add_data(value)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            img.save(buf, format='PNG')
        elif code_type == 'barcode':
            try:
                import barcode as python_barcode
                from barcode.writer import ImageWriter
            except ImportError:
                _logger.warning("python-barcode library not installed, using fallback")
                return fallback
            try:
                code128 = python_barcode.get_barcode_class('code128')
                bc = code128(value, writer=ImageWriter())
                bc.write(buf, options={'module_height': 10, 'font_size': 10, 'text_distance': 2})
            except Exception as e:
                raise ValidationError(_("Cannot generate a barcode for '%s': %s") % (value, e))
        else:
            return ''
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')
        return '<img src="data:image/png;base64,' + b64 + '" style="max-width:100%;" />'

    def _get_print_data(self):
        """Build template variable dict for print label rendering"""
        from markupsafe import escape
        profile = self.user_profile_id
        partner = profile.partner_id
        raw = {
            'order_name': profile.name or '',
            'customer_name': partner.name or '',
            'customer_phone': partner.phone or '',
            'customer_email': partner.email or '',
            'customer_address': ', '.join(filter(None, [
                partner.street, partner.street2, partner.city,
                partner.state_id.name if partner.state_id else '',
                partner.country_id.name if partner.country_id else '',
            ])),
            'product_name': profile.profile_id.name or '',
            'total_cost': f'{profile.total_cost:,.0f}',
            'paid_amount': f'{profile.paid_amount:,.0f}',
            'remaining_amount': f'{profile.remaining_amount:,.0f}',
            'payment_status': dict(profile._fields['payment_status'].selection).get(profile.payment_status, ''),
            'order_date': str(profile.create_date.date()) if profile.create_date else '',
            'address': profile.address or '',
            'order_notes': profile.notes or '',
            'order_result': profile.result or '',
            'step_name': self.step_id.name or '',
            'step_cost': f'{self.cost:,.0f}',
            'step_description': self.description or '',
            'step_progress_notes': self.progress_notes or '',
            'step_manager_notes': self.manager_notes or '',
            'step_result': self.result or '',
            'tracking_number': self.tracking_number or '',
            'barcode_value': self.barcode_value or '',
            'qrcode_value': self.qrcode_value or '',
            'print_date': str(fields.Date.today()),
        }
        # address/notes arrive through the public order API and are rendered in the
        # staff user's print window, so every text value must be escaped
        return {key: str(escape(value)).replace('\n', '<br/>') for key, value in raw.items()}

    def _check_auto_complete_profile(self):
        """Auto complete user.profile if is_auto_complete is enabled and all selected steps are completed"""
        profile = self.user_profile_id
        if not profile or not profile.profile_id.is_auto_complete:
            return
        if profile.state in ('completed', 'receipted', 'invoiced'):
            return
        selected_steps = profile.user_step_ids.filtered('is_selected')
        if selected_steps and all(s.state == 'completed' for s in selected_steps):
            profile.write({
                'state': 'completed',
                'actual_completion_date': fields.Date.today(),
            })
            profile.message_post(body=_("Profile auto-completed: all steps approved"))

    def _notify_manager_completion(self):
        """Notify manager about step completion"""
        managers = self.env['res.users'].search([('group_ids', 'in', self.env.ref(
            'isd_profile_management.group_profile_manager').id)])

        for manager in managers:
            self.activity_schedule(
                'mail.mail_activity_data_todo',
                user_id=manager.id,
                summary=_('Step Completion Approval Required'),
                note=_('Step "%s" completed by %s needs approval.') % (
                    self.name, self.user_profile_id.partner_id.name or '')
            )

# External Service Integrations and Utilities
