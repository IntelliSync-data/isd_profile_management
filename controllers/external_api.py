# -*- coding: utf-8 -*-
import hashlib
import hmac
import json
import logging
from odoo import http, fields, _
from odoo.http import request
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class ExternalProfileAPIController(http.Controller):
    """
    External API controller for profile package creation and payment confirmation
    For external websites that don't have user login
    """

    @http.route('/api/profile/package-info', type='jsonrpc', auth='public', methods=['POST'], csrf=False, cors='*')
    def get_package_info(self, **kwargs):
        try:
            lang = self._apply_lang(kwargs)
            package_id = kwargs.get('package_id')
            if not package_id:
                return {
                    'success': False,
                    'error': 'Package ID is required',
                    'error_code': 'MISSING_PACKAGE_ID'
                }

            package = request.env['profile.management'].sudo().browse(package_id)
            if not package.exists():
                return {
                    'success': False,
                    'error': 'Package not found',
                    'error_code': 'PACKAGE_NOT_FOUND'
                }

            active_steps = package.step_ids.filtered(lambda s: s.state == 'active')

            # Same list the Odoo checkout popup offers, so both stay in sync:
            # live methods for a Live package, test methods for a Demo one
            methods = request.env['payment.method.select.wizard'].sudo()._get_available_methods(package)
            base_url = request.env['ir.config_parameter'].sudo().get_param('web.base.url', '')

            return {
                'success': True,
                'lang': lang,
                'languages': [
                    {'code': lang.code, 'name': lang.name}
                    for lang in request.env['res.lang'].sudo().search([('active', '=', True)])
                ],
                'payment_methods': [{
                    'id': method.id,
                    'name': method.name,
                    'type': method.payment_provider or '',
                    # guarded: isd_payment may still be running a version without them
                    'description': (method.description or '') if 'description' in method._fields else '',
                    'environment': (method.environment or '') if 'environment' in method._fields else '',
                    'image_url': f"{base_url}/web/image/isd_payment.method/{method.id}/image" if method.image else '',
                    # Account details for a customer paying by transfer instead of QR
                    'transfer': method.get_transfer_info() if hasattr(method, 'get_transfer_info') else {},
                    # Wording to show for this method, e.g. how to pay in cash
                    'notice': method.get_notice() if hasattr(method, 'get_notice') else {},
                } for method in methods],
                'package': {
                    'id': package.id,
                    'name': package.name,
                    'description': package.description or '',
                    'state': package.state,
                    'package_cost': package.package_cost,
                    'use_promotional_price': package.use_promotional_price,
                    'promotional_cost': package.promotional_cost,
                    'total_cost': package.total_cost,
                    'total_cost_display': package.total_cost_display,
                    'allow_half_payment': package.allow_half_payment,
                    'services': [{
                        'id': step.id,
                        'name': step.name,
                        'cost': step.cost,
                    } for step in active_steps],
                }
            }

        except Exception as e:
            _logger.exception("Error getting package info via external API")
            return {
                'success': False,
                'error': str(e),
                'error_code': 'INTERNAL_ERROR'
            }

    @http.route('/api/profile/create', type='jsonrpc', auth='public', methods=['POST'], csrf=False, cors='*')
    def create_profile_package(self, **kwargs):
        """
        Create profile package for external user

        Input JSON:
        {
            "package_id": 123,
            "email": "user@example.com",
            "name": "Nguyen Van A",  (optional)
            "phone": "0901234567",  (optional)
            "notes": "Customer info: Name, Phone, Address",
            "address": "123 Nguyen Hue, District 1, Ho Chi Minh City",  (optional)
            "payment_method_id": 1
        }

        Output JSON:
        {
            "success": true,
            "user_profile_id": 456,
            "transaction_id": "TEST_ABC123",
            "qr_url": "https://...",
            "amount": 2000000
        }
        """
        try:
            self._apply_lang(kwargs)
            # Get input parameters
            package_id = kwargs.get('package_id')
            email = kwargs.get('email')
            notes = kwargs.get('notes', '')
            address = kwargs.get('address') or ''
            name = kwargs.get('name') or ''
            phone = kwargs.get('phone') or ''
            payment_method_id = kwargs.get('payment_method_id')
            half_payment = kwargs.get('half_payment', False)
            metadata, metadata_error = self._validate_metadata(kwargs.get('metadata'))
            if metadata_error:
                return metadata_error

            for label, value, code in (
                ('Address', address, 'INVALID_ADDRESS'),
                ('Name', name, 'INVALID_NAME'),
                ('Phone', phone, 'INVALID_PHONE'),
            ):
                if not isinstance(value, str):
                    return {
                        'success': False,
                        'error': '%s must be a string' % label,
                        'error_code': code
                    }
            name = name.strip()
            phone = phone.strip()

            # Validate input
            if not package_id:
                return {
                    'success': False,
                    'error': 'Package ID is required',
                    'error_code': 'MISSING_PACKAGE_ID'
                }

            if not email:
                return {
                    'success': False,
                    'error': 'Email is required',
                    'error_code': 'MISSING_EMAIL'
                }

            # Check if package exists
            package = request.env['profile.management'].sudo().browse(package_id)
            if not package.exists():
                return {
                    'success': False,
                    'error': 'Package not found',
                    'error_code': 'PACKAGE_NOT_FOUND'
                }

            if package.state != 'active':
                return {
                    'success': False,
                    'error': 'Package is not active',
                    'error_code': 'PACKAGE_INACTIVE'
                }

            # Without a method the order is created and paid for later, through
            # /api/profile/create-payment
            payment_method = request.env['isd_payment.method'].sudo().browse(payment_method_id) \
                if payment_method_id else None
            if payment_method_id:
                if not payment_method.exists():
                    return {
                        'success': False,
                        'error': 'Payment method not found',
                        'error_code': 'PAYMENT_METHOD_NOT_FOUND'
                    }

                # A Demo package must not be paid with a live method, and a Live
                # package must not be paid with a test one
                Wizard = request.env['payment.method.select.wizard'].sudo()
                if payment_method not in Wizard._get_available_methods(package):
                    return {
                        'success': False,
                        'error': 'This payment method cannot be used for this package',
                        'error_code': 'PAYMENT_METHOD_NOT_ALLOWED'
                    }

            # The website posts full contact details to isd_chatbot's /api/inquiry, so
            # reuse them when this API is called with the email only. Guarded because
            # isd_chatbot is not a dependency of this module.
            if (not name or not phone) and 'customer.inquiry' in request.env:
                inquiry = request.env['customer.inquiry'].sudo().search(
                    [('email', '=', email)], order='id desc', limit=1)
                if inquiry:
                    name = name or inquiry.name or ''
                    phone = phone or inquiry.phone or ''

            # Find or create contact by email
            Partner = request.env['res.partner'].sudo()
            domain = [('email', '=', email)]
            # isd_affiliate gives an affiliate a contact of its own, even with a
            # customer's email: the order belongs to the customer's contact, never
            # to the affiliate's. Guarded because isd_affiliate is not a dependency.
            if 'is_affiliate' in Partner._fields:
                domain.append(('is_affiliate', '=', False))
            partner = Partner.search(domain, limit=1)
            if not partner:
                partner_vals = {
                    # fall back to the email local part when the caller sends no name
                    'name': name or email.split('@')[0],
                    'email': email,
                }
                if phone:
                    partner_vals['phone'] = phone
                # customer_rank only exists when the 'account' module is installed
                if 'customer_rank' in Partner._fields:
                    partner_vals['customer_rank'] = 1
                partner = Partner.create(partner_vals)
            else:
                # Complete an existing contact without overwriting what it already has
                missing_vals = {}
                if name and (not partner.name or partner.name == email.split('@')[0]):
                    missing_vals['name'] = name
                if phone and not partner.phone:
                    missing_vals['phone'] = phone
                if missing_vals:
                    partner.write(missing_vals)

            # Get all active steps from package
            active_steps = package.step_ids.filtered(lambda s: s.state == 'active')

            # Validate package has steps
            if not active_steps:
                return {
                    'success': False,
                    'error': 'Package has no active steps configured',
                    'error_code': 'NO_STEPS'
                }

            # Calculate and lock total cost at time of order
            if package.use_promotional_price:
                total_amount = package.promotional_cost
            else:
                total_amount = sum(active_steps.mapped('cost')) + (package.package_cost or 0)
            if total_amount <= 0:
                total_amount = package.total_cost or 0

            # Claim the child before the order exists, in this same transaction:
            # whoever gets the row lock gets the child, the other is told it is
            # gone. If anything below fails, the rollback frees it again.
            gift = (metadata or {}).get('gift')
            gift_product_id = gift.get('product_id') if isinstance(gift, dict) else None
            if gift_product_id:
                claimed, product = request.env['user.profile'].sudo().claim_gift_product(
                    gift_product_id)
                if not claimed:
                    return {
                        'success': False,
                        'error': 'This child has just been taken by someone else',
                        'error_code': 'child_unavailable'
                    }
                if product:
                    # The browser took the name from a URL, so a customer could
                    # have edited it. The id is what was actually reserved.
                    gift['child_name'] = product.name or gift.get('child_name') or ''
                    # Whoever handles the order needs what the staff wrote about
                    # this child, not only what the customer typed
                    notes = '\n'.join(part for part in (notes, product.note) if part)

            # Always create a new user profile (each purchase is a separate order)
            user_profile = request.env['user.profile'].sudo().with_context(skip_create_steps=True).create({
                'partner_id': partner.id,
                'profile_id': package.id,
                'state': 'new',
                'assigned_date': fields.Datetime.now(),
                'notes': notes,
                'metadata': metadata,
                'address': address or False,
                'locked_cost': total_amount,
            })

            # Create user step instances for all steps
            user_step_ids = []
            for step in active_steps:
                user_step = request.env['user.step'].sudo().create({
                    'step_id': step.id,
                    'user_profile_id': user_profile.id,
                    'state': 'not_started',
                    'payment_status': 'not_paid',
                    'is_selected': True,
                    'cost': step.cost,
                })
                user_step_ids.append(user_step.id)

            # Flush to database to ensure user_step records exist
            request.env.cr.flush()

            # Validate total amount
            if total_amount <= 0:
                return {
                    'success': False,
                    'error': 'Package has no cost or all steps are free',
                    'error_code': 'INVALID_AMOUNT'
                }

            # No method means no payment yet, so the customer page shows the
            # full price and starts the payment itself later
            if not payment_method:
                user_profile._send_order_confirmation_email()
                user_profile.message_post(
                    body=_("Order created via external API without a payment method. "
                           "Email: %s, Notes: %s") % (email, notes),
                    message_type='comment',
                    subtype_xmlid='mail.mt_note'
                )
                return {
                    'success': True,
                    'user_profile_id': user_profile.id,
                    'order_code': user_profile.order_code,
                    'amount': total_amount,
                }

            # Half payment: pay 50%
            if half_payment:
                if not package.allow_half_payment:
                    return {
                        'success': False,
                        'error': 'This package is paid in full, not in halves',
                        'error_code': 'HALF_PAYMENT_NOT_ALLOWED'
                    }
                total_amount = total_amount / 2

            # Create profile payment (link to user_step records that were just created)
            profile_payment = request.env['profile.payment'].sudo().create({
                'user_profile_id': user_profile.id,
                'partner_id': partner.id,
                'amount': total_amount,
                'step_ids': [(6, 0, user_step_ids)],
                'state': 'draft',
            })

            # Generate QR code via isd_payment integration
            payment_response = profile_payment.with_context(
                payment_method_id=payment_method_id
            ).action_create_isd_payment_external(payment_method)

            # Profile stays in 'new' state, payment_status remains 'not_yet_paid'

            # Send order confirmation email
            user_profile._send_order_confirmation_email(payment=profile_payment)

            # Log creation (but don't send to end user unless enabled)
            user_profile.message_post(
                body=_("Profile created via external API. Email: %s, Notes: %s") % (email, notes),
                message_type='comment',  # Internal note, not sent to user
                subtype_xmlid='mail.mt_note'  # Internal note subtype
            )

            result = {
                'success': True,
                'user_profile_id': user_profile.id,
                'order_code': user_profile.order_code,
                'transaction_id': payment_response.get('transaction_id'),
                'amount': total_amount,
            }
            # Include provider-specific response fields
            if payment_response.get('redirect_url'):
                result['redirect_url'] = payment_response['redirect_url']
            if payment_response.get('amount_usd'):
                result['amount_usd'] = payment_response['amount_usd']
            if payment_response.get('qr_url'):
                result['qr_url'] = payment_response['qr_url']
            if hasattr(payment_method, 'get_transfer_info'):
                result['transfer'] = payment_method.get_transfer_info()
            if hasattr(payment_method, 'get_notice'):
                result['notice'] = payment_method.get_notice()
            return result

        except Exception as e:
            _logger.exception("Error creating profile package via external API")
            return {
                'success': False,
                'error': str(e),
                'error_code': 'INTERNAL_ERROR'
            }

    @http.route('/api/profile/confirm-payment', type='jsonrpc', auth='public', methods=['POST'], csrf=False, cors='*')
    def confirm_payment(self, **kwargs):
        """
        Confirm payment for profile package

        Input JSON:
        {
            "user_profile_id": 456,
            "transaction_code": "TEST_ABC123"
        }

        Output JSON:
        {
            "success": true,
            "message": "Payment confirmed successfully"
        }
        """
        try:
            # Get input parameters
            user_profile_id = kwargs.get('user_profile_id')
            transaction_code = kwargs.get('transaction_code')

            # Validate input
            if not user_profile_id:
                return {
                    'success': False,
                    'error': 'User Profile ID is required',
                    'error_code': 'MISSING_USER_PROFILE_ID'
                }

            if not transaction_code:
                return {
                    'success': False,
                    'error': 'Transaction code is required',
                    'error_code': 'MISSING_TRANSACTION_CODE'
                }

            # Find user profile
            user_profile = request.env['user.profile'].sudo().browse(user_profile_id)
            if not user_profile.exists():
                return {
                    'success': False,
                    'error': 'User profile not found',
                    'error_code': 'USER_PROFILE_NOT_FOUND'
                }

            # Find payment by user_profile_id and transaction_code
            payment = request.env['profile.payment'].sudo().search([
                ('user_profile_id', '=', user_profile_id),
                ('transaction_id', '=', transaction_code)
            ], limit=1)

            if not payment:
                return {
                    'success': False,
                    'error': 'Payment not found with given transaction code',
                    'error_code': 'PAYMENT_NOT_FOUND'
                }

            # Check if already confirmed
            if payment.state == 'confirmed':
                return {
                    'success': True,
                    'message': 'Payment already confirmed'
                }

            # Confirm payment
            payment.action_confirm()

            return {
                'success': True,
                'message': 'Payment confirmed successfully'
            }

        except Exception as e:
            _logger.exception("Error confirming payment via external API")
            return {
                'success': False,
                'error': str(e),
                'error_code': 'INTERNAL_ERROR'
            }

    def _apply_lang(self, kwargs):
        """Answer in the language the caller asked for.

        Applied to the whole request rather than to the notice alone, so the
        stage and payment labels come back translated too. An unknown or
        uninstalled language is ignored, leaving the default.
        """
        wanted = (kwargs.get('lang') or '').strip()
        if not wanted:
            return ''

        Lang = request.env['res.lang'].sudo()
        lang = Lang.search([('code', '=', wanted), ('active', '=', True)], limit=1)
        if not lang:
            # Accept "vi" for "vi_VN", which is what a browser usually sends
            lang = Lang.search(
                [('code', '=like', '%s%%' % wanted.split('_')[0]), ('active', '=', True)],
                limit=1)
        if not lang:
            _logger.info("Requested language %s is not installed, using the default", wanted)
            return ''

        request.update_context(lang=lang.code)
        return lang.code

    # 8 KB is room for a sizeable object and still nothing a public endpoint
    # has to think twice about storing
    MAX_METADATA_BYTES = 8 * 1024

    def _validate_metadata(self, metadata):
        """Check the shape and the size, never the contents.

        The caller owns what goes inside; this endpoint is public, so it owns
        the fact that it is an object and that it is not enormous.
        Returns (metadata, error_dict); exactly one of them is filled.
        """
        if metadata in (None, '', False):
            return None, None
        if not isinstance(metadata, dict):
            return None, {
                'success': False,
                'error': 'metadata must be an object',
                'error_code': 'INVALID_METADATA'
            }
        try:
            size = len(json.dumps(metadata).encode())
        except (TypeError, ValueError):
            return None, {
                'success': False,
                'error': 'metadata must be JSON-serialisable',
                'error_code': 'INVALID_METADATA'
            }
        if size > self.MAX_METADATA_BYTES:
            return None, {
                'success': False,
                'error': 'metadata is larger than %s bytes' % self.MAX_METADATA_BYTES,
                'error_code': 'METADATA_TOO_LARGE'
            }
        return metadata, None

    def _find_order(self, user_profile_id=None, order_code=None):
        """Resolve an order from its id or from the code the customer sees.

        Returns (user_profile, error_dict); exactly one of them is filled.
        """
        if user_profile_id:
            try:
                user_profile_id = int(user_profile_id)
            except (TypeError, ValueError):
                return None, {
                    'success': False,
                    'error': 'user_profile_id must be an integer',
                    'error_code': 'INVALID_USER_PROFILE_ID'
                }
            user_profile = request.env['user.profile'].sudo().browse(user_profile_id)
        elif order_code:
            # The order's own public code first, then the older references: the
            # gateway transaction id, or the payment reference it falls back to
            user_profile = request.env['user.profile'].sudo().search(
                [('order_code', '=', order_code)], limit=1)
            if not user_profile:
                payment = request.env['profile.payment'].sudo().search(
                    ['|', ('transaction_id', '=', order_code),
                     ('name', '=', order_code)], limit=1)
                user_profile = payment.user_profile_id
        else:
            return None, {
                'success': False,
                'error': 'Either user_profile_id or order_code is required',
                'error_code': 'MISSING_ORDER_REFERENCE'
            }

        if not user_profile or not user_profile.exists():
            return None, {
                'success': False,
                'error': 'Order not found',
                'error_code': 'ORDER_NOT_FOUND'
            }
        return user_profile, None

    @http.route('/api/profile/payment-webhook', type='http', auth='public', methods=['POST'], csrf=False, cors='*')
    def payment_webhook(self, **kwargs):
        """Told by the payment system that a transaction was paid.

        The two modules usually share one Odoo, where the order is updated
        directly and this endpoint is never called. It exists for the case where
        they live on separate systems and HTTP is the only way across.

        Authenticated by X-ISD-Signature, an HMAC-SHA256 of the raw body keyed
        with the secret from Profile Management settings. Idempotent: a payment
        already confirmed is left alone, so a retry costs nothing.
        """
        raw_body = request.httprequest.get_data(as_text=True)

        def respond(body, status=200):
            return request.make_response(
                json.dumps(body),
                headers=[('Content-Type', 'application/json')],
                status=status,
            )

        secret = request.env['ir.config_parameter'].sudo().get_param(
            'isd_profile_management.pm_payment_webhook_secret', '')
        if not secret:
            _logger.warning("payment-webhook called but no secret is configured")
            return respond({'success': False, 'error': 'Webhook secret is not configured'}, 503)

        signature = request.httprequest.headers.get('X-ISD-Signature', '')
        expected = hmac.new(
            secret.encode(), (raw_body or '').encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            _logger.warning("payment-webhook rejected a bad signature from %s",
                            request.httprequest.remote_addr)
            return respond({'success': False, 'error': 'Invalid signature'}, 401)

        try:
            payload = json.loads(raw_body) if raw_body else {}
        except ValueError:
            return respond({'success': False, 'error': 'Invalid JSON'}, 400)

        _logger.info("payment-webhook received: %s", raw_body[:1000])

        if payload.get('event') != 'transaction.confirmed':
            return respond({'success': True, 'ignored': payload.get('event') or ''})

        transaction_code = payload.get('transaction_id') or ''
        if not transaction_code:
            return respond({'success': False, 'error': 'transaction_id is required'}, 400)

        payments = request.env['profile.payment'].sudo().search(
            [('transaction_id', '=', transaction_code)])
        if not payments:
            # Someone else's transaction: answer 200 so the sender stops retrying
            _logger.info("payment-webhook: no payment for %s", transaction_code)
            return respond({'success': True, 'matched': False})

        confirmed = 0
        for payment in payments.filtered(lambda p: p.state != 'confirmed'):
            amount = float(payload.get('amount') or 0)
            if amount and abs(amount - payment.amount) > 1:
                _logger.warning(
                    "payment-webhook: %s reports %s but the payment expects %s",
                    transaction_code, amount, payment.amount)
            if payment.state == 'cancelled':
                payment.message_post(body=_(
                    "Money was received on this cancelled payment: "
                    "an old QR code or payment link was used."))
            # Only this payment received money, so the order must not go on to
            # confirm whatever else is still waiting on it
            payment.with_context(isd_skip_cash_confirm=True).action_confirm()
            confirmed += 1

        return respond({
            'success': True,
            'matched': True,
            'confirmed': confirmed,
            'payment_status': payments[0].user_profile_id.payment_status,
        })

    @http.route('/api/profile/create-payment', type='jsonrpc', auth='public', methods=['POST'], csrf=False, cors='*')
    def create_payment(self, **kwargs):
        """
        Start a new payment on an order that already exists.

        Input JSON:
        {
            "order_code": "BP_XXX",
            "payment_method_id": 3,
            "half_payment": false
        }

        `user_profile_id` is accepted in place of `order_code`. `half_payment`
        collects half of what is left, for a deposit. Any transaction still
        waiting on this order is cancelled first, so the customer is never left
        with two live QR codes.
        """
        try:
            self._apply_lang(kwargs)
            user_profile, error = self._find_order(
                kwargs.get('user_profile_id'),
                kwargs.get('order_code') or kwargs.get('transaction_code'))
            if error:
                return error

            if user_profile.state == 'cancelled':
                return {
                    'success': False,
                    'error': 'Order is cancelled',
                    'error_code': 'ORDER_CANCELLED'
                }

            if user_profile.payment_status == 'paid':
                return {
                    'success': False,
                    'error': 'Order is already paid',
                    'error_code': 'ALREADY_PAID'
                }

            payment_method_id = kwargs.get('payment_method_id')
            payment_method = request.env['isd_payment.method'].sudo().browse(
                payment_method_id) if payment_method_id else None
            if not payment_method or not payment_method.exists():
                return {
                    'success': False,
                    'error': 'Payment method not found',
                    'error_code': 'PAYMENT_METHOD_NOT_FOUND'
                }

            # Same rule as /api/profile/create: a Demo package must not reach a
            # live gateway
            Wizard = request.env['payment.method.select.wizard'].sudo()
            if payment_method not in Wizard._get_available_methods(user_profile.profile_id):
                return {
                    'success': False,
                    'error': 'This payment method cannot be used for this package',
                    'error_code': 'PAYMENT_METHOD_NOT_ALLOWED'
                }

            # Drop whatever was still waiting, gateway side included
            user_profile._cancel_open_payments()

            amount = user_profile.remaining_amount or user_profile.total_cost
            if kwargs.get('half_payment'):
                if not user_profile.profile_id.allow_half_payment:
                    return {
                        'success': False,
                        'error': 'This package is paid in full, not in halves',
                        'error_code': 'HALF_PAYMENT_NOT_ALLOWED'
                    }
                # A deposit: the rest is collected with another call later
                amount = amount / 2
            if amount <= 0:
                return {
                    'success': False,
                    'error': 'Order has nothing left to pay',
                    'error_code': 'INVALID_AMOUNT'
                }

            profile_payment = request.env['profile.payment'].sudo().create({
                'user_profile_id': user_profile.id,
                'partner_id': user_profile.partner_id.id if user_profile.partner_id else False,
                'amount': amount,
                'step_ids': [(6, 0, user_profile.user_step_ids.ids)],
                'state': 'draft',
            })

            payment_response = profile_payment.with_context(
                payment_method_id=payment_method.id
            ).action_create_isd_payment_external(payment_method)

            user_profile.message_post(
                body=_("New payment started via external API: %s") % (
                    payment_response.get('transaction_id') or ''),
                message_type='comment',
                subtype_xmlid='mail.mt_note'
            )

            isd_tx = profile_payment.isd_transaction_id
            result = {
                'success': True,
                'user_profile_id': user_profile.id,
                'order_code': user_profile.order_code,
                'transaction_id': payment_response.get('transaction_id'),
                'amount': amount,
                # So the page can count down to the real deadline
                'expired_at': fields.Datetime.to_string(isd_tx.expired_at) if isd_tx else '',
            }
            if payment_response.get('redirect_url'):
                result['redirect_url'] = payment_response['redirect_url']
            if payment_response.get('amount_usd'):
                result['amount_usd'] = payment_response['amount_usd']
            if payment_response.get('qr_url'):
                result['qr_url'] = payment_response['qr_url']
            if hasattr(payment_method, 'get_transfer_info'):
                result['transfer'] = payment_method.get_transfer_info()
            if hasattr(payment_method, 'get_notice'):
                result['notice'] = payment_method.get_notice()
            return result

        except Exception as e:
            _logger.exception("Error creating a payment via external API")
            return {
                'success': False,
                'error': str(e),
                'error_code': 'INTERNAL_ERROR'
            }

    @http.route('/api/profile/cancel-order', type='jsonrpc', auth='public', methods=['POST'], csrf=False, cors='*')
    def cancel_order(self, **kwargs):
        """
        Give up an order that was never paid, and put its child back on offer.

        Input JSON:
        {
            "order_code": "KXM7PQR4TZWD"
        }

        One step on purpose. Releasing the child while leaving the order alive
        would let a second customer pay for the child the first one still holds
        a payment link for, which is the very thing reserving it prevents.
        """
        try:
            user_profile, error = self._find_order(
                kwargs.get('user_profile_id'),
                kwargs.get('order_code') or kwargs.get('transaction_code'))
            if error:
                # Lowercase codes here, as the caller of this endpoint expects
                return {
                    'success': False,
                    'error': error['error'],
                    'error_code': 'order_not_found',
                }

            if user_profile.state == 'cancelled':
                # Already where the caller wants it
                return {'success': True, 'already_cancelled': True}

            # The gateway may have confirmed the transaction without the payment
            # here having caught up yet, so look at both before letting go
            paid = user_profile.payment_status in ('paid', 'half_paid') or any(
                payment.state == 'confirmed'
                or payment.isd_transaction_id.status == 'confirmed'
                for payment in user_profile.payment_ids)
            if paid:
                return {
                    'success': False,
                    'error': 'This order has already been paid',
                    'error_code': 'order_paid',
                }

            # Stop whatever is still waiting for money, then close the order,
            # then free the child. One request, so one transaction: a failure
            # anywhere leaves everything as it was.
            user_profile._cancel_open_payments()
            user_profile.action_cancel_profile()
            user_profile.release_gift_product()

            _logger.info("Order %s cancelled through the API", user_profile.order_code)
            return {'success': True}

        except Exception as e:
            _logger.exception("Error cancelling an order via external API")
            return {
                'success': False,
                'error': str(e),
                'error_code': 'INTERNAL_ERROR'
            }

    @http.route('/api/profile/order-info', type='jsonrpc', auth='public', methods=['POST'], csrf=False, cors='*')
    def get_order_info(self, **kwargs):
        """
        Everything a checkout page needs about one order and its current payment.

        Input JSON (one of the references is required):
        {
            "user_profile_id": 456,
            "order_code": "TEST_ABC123",
            "refresh": false
        }

        `order_code` is the code the customer sees, which is the gateway
        transaction id or, when there is none, the payment reference.
        `transaction_code` is accepted as an alias for it.

        `refresh` asks the payment provider for the live status before answering,
        which is slower but authoritative.
        """
        try:
            self._apply_lang(kwargs)
            user_profile_id = kwargs.get('user_profile_id')
            order_code = kwargs.get('order_code') or kwargs.get('transaction_code')
            refresh = bool(kwargs.get('refresh'))

            Payment = request.env['profile.payment'].sudo()
            payment = Payment.browse()

            user_profile, error = self._find_order(user_profile_id, order_code)
            if error:
                return error

            if order_code:
                # Report the transaction the caller asked about, not the latest one,
                # as long as it really belongs to this order
                payment = Payment.search(
                    ['&', ('user_profile_id', '=', user_profile.id),
                     '|', ('transaction_id', '=', order_code),
                     ('name', '=', order_code)], limit=1)

            # Without an explicit transaction code, report the payment that is
            # actually in play: the latest one that was not cancelled
            if not payment:
                live_payments = user_profile.payment_ids.filtered(
                    lambda p: p.state != 'cancelled')
                payment = (live_payments or user_profile.payment_ids).sorted('id')[-1:]

            if payment and refresh and payment.state != 'confirmed':
                try:
                    payment.action_check_payment_status()
                except Exception:
                    # A provider hiccup must not break the whole response
                    _logger.exception(
                        "order-info: could not refresh payment %s", payment.transaction_id)

            isd_tx = payment.isd_transaction_id
            if payment and not isd_tx and payment.transaction_id:
                isd_tx = request.env['isd_payment.transaction'].sudo().search(
                    [('transaction_id', '=', payment.transaction_id)], limit=1)

            base_url = request.env['ir.config_parameter'].sudo().get_param('web.base.url', '')
            partner = user_profile.partner_id
            state_labels = dict(user_profile._fields['state'].selection)
            payment_labels = dict(user_profile._fields['payment_status'].selection)

            order_data = {
                'id': user_profile.id,
                'name': user_profile.name or '',
                'state': user_profile.state,
                'state_label': state_labels.get(user_profile.state, ''),
                'payment_status': user_profile.payment_status,
                'payment_status_label': payment_labels.get(user_profile.payment_status, ''),
                'total_cost': user_profile.total_cost,
                'paid_amount': user_profile.paid_amount,
                'remaining_amount': user_profile.remaining_amount,
                'progress_percentage': user_profile.progress_percentage,
                'address': user_profile.address or '',
                'notes': user_profile.notes or '',
                'metadata': user_profile.metadata or {},
                'created_at': fields.Datetime.to_string(user_profile.create_date) or '',
                'start_date': fields.Date.to_string(user_profile.start_date) or '',
                'customer': {
                    'name': partner.name or '',
                    'email': partner.email or '',
                    'phone': partner.phone or '',
                },
                'package': {
                    'id': user_profile.profile_id.id,
                    'name': user_profile.profile_id.name or '',
                },
                'services': [{
                    'id': step.id,
                    'name': step.name or '',
                    'cost': step.cost,
                    'state': step.state,
                    'is_selected': step.is_selected,
                } for step in user_profile.user_step_ids],
            }

            transaction_data = None
            if payment:
                method = payment.payment_method_id
                transaction_data = {
                    'transaction_id': payment.transaction_id or '',
                    'payment_state': payment.state,
                    'amount': payment.amount,
                    'status': isd_tx.status if isd_tx else '',
                    'is_expired': bool(isd_tx.is_expired) if isd_tx else False,
                    'expired_at': fields.Datetime.to_string(isd_tx.expired_at) if isd_tx else '',
                    'confirmed_at': fields.Datetime.to_string(isd_tx.confirmed_at) if isd_tx else '',
                    'qr_url': (isd_tx.qr_url or '') if isd_tx else '',
                    # PayPal and VNPay send the customer to their own page instead
                    'payment_url': ((isd_tx.paypal_redirect_url or isd_tx.vnpay_redirect_url or '')
                                    if isd_tx else ''),
                    'payment_method': {
                        'id': method.id,
                        'name': method.name or '',
                        'type': method.payment_provider or '',
                        'environment': (method.environment or '') if 'environment' in method._fields else '',
                        'image_url': f"{base_url}/web/image/isd_payment.method/{method.id}/image" if method.image else '',
                    # Account details for a customer paying by transfer instead of QR
                    'transfer': method.get_transfer_info() if hasattr(method, 'get_transfer_info') else {},
                    # Wording to show for this method, e.g. how to pay in cash
                    'notice': method.get_notice() if hasattr(method, 'get_notice') else {},
                    } if method else None,
                }

            # What the caller should do next, so the page does not have to guess
            tx_status = transaction_data['status'] if transaction_data else ''
            if user_profile.payment_status == 'paid' or tx_status == 'confirmed' \
                    or (payment and payment.state == 'confirmed'):
                next_action = 'done'
            elif not payment:
                next_action = 'checkout'
            elif tx_status in ('cancelled', 'failed', 'expired') or transaction_data['is_expired']:
                next_action = 'recheckout'
            else:
                next_action = 'wait'

            return {
                'success': True,
                'next_action': next_action,
                'order': order_data,
                'transaction': transaction_data,
            }

        except Exception as e:
            _logger.exception("Error getting order info via external API")
            return {
                'success': False,
                'error': str(e),
                'error_code': 'INTERNAL_ERROR'
            }

    @http.route('/api/profile/check-payment', type='jsonrpc', auth='public', methods=['POST'], csrf=False, cors='*')
    def check_payment_status(self, **kwargs):
        """
        Check payment status for profile package

        Input JSON:
        {
            "user_profile_id": 456,
            "transaction_code": "TEST_ABC123"
        }

        Output JSON:
        {
            "success": true,
            "status": "confirmed",  // pending, confirmed, expired
            "message": "Payment confirmed successfully"
        }
        """
        try:
            # Get input parameters
            user_profile_id = kwargs.get('user_profile_id')
            transaction_code = kwargs.get('transaction_code')

            # Validate input
            if not user_profile_id:
                return {
                    'success': False,
                    'error': 'User Profile ID is required',
                    'error_code': 'MISSING_USER_PROFILE_ID'
                }

            if not transaction_code:
                return {
                    'success': False,
                    'error': 'Transaction code is required',
                    'error_code': 'MISSING_TRANSACTION_CODE'
                }

            # Find user profile
            user_profile = request.env['user.profile'].sudo().browse(user_profile_id)
            if not user_profile.exists():
                return {
                    'success': False,
                    'error': 'User profile not found',
                    'error_code': 'USER_PROFILE_NOT_FOUND'
                }

            # Find payment by user_profile_id and transaction_code
            payment = request.env['profile.payment'].sudo().search([
                ('user_profile_id', '=', user_profile_id),
                ('transaction_id', '=', transaction_code)
            ], limit=1)

            if not payment:
                return {
                    'success': False,
                    'error': 'Payment not found with given transaction code',
                    'error_code': 'PAYMENT_NOT_FOUND'
                }

            # Check payment status via isd_payment
            result = payment.action_check_payment_status()

            return {
                'success': True,
                'status': result.get('status'),
                'message': result.get('message')
            }

        except Exception as e:
            _logger.exception("Error checking payment status via external API")
            return {
                'success': False,
                'error': str(e),
                'error_code': 'INTERNAL_ERROR'
            }
