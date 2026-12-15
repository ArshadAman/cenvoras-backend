from rest_framework import serializers
from .models import User
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from django.utils import timezone
from datetime import timedelta
from subscription.services import get_tenant_plan, get_effective_plan_code, get_effective_limit, is_vip_user

class QuickSignupSerializer(serializers.ModelSerializer):
    """Minimal friction signup - only essential fields"""
    password = serializers.CharField(write_only=True, min_length=8)
    confirm_password = serializers.CharField(write_only=True)
    
    class Meta:
        model = User
        fields = ('email', 'password', 'confirm_password', 'phone', 'business_name', 'country', 'trn', 'gstin', 'state', 'city')
        extra_kwargs = {
            'gstin': {'required': False, 'allow_blank': True, 'allow_null': True},
            'trn': {'required': False, 'allow_blank': True, 'allow_null': True},
            'country': {'required': False},
            'state': {'required': False, 'allow_blank': True, 'allow_null': True},
            'city': {'required': False, 'allow_blank': True, 'allow_null': True},
        }
    
    def validate(self, attrs):
        if attrs['password'] != attrs['confirm_password']:
            raise serializers.ValidationError("Passwords don't match")
        email = attrs.get('email', '').strip().lower()
        phone = attrs.get('phone', '').strip()
        if User.objects.filter(email__iexact=email, parent__isnull=True).exists() or (
            phone and User.objects.filter(phone=phone, parent__isnull=True).exists()
        ):
            raise serializers.ValidationError(
                "Unable to register with these details. Please sign in or reset your password."
            )
        return attrs
    
    def validate_email(self, value):
        return (value or '').strip().lower()
    
    def validate_phone(self, value):
        return (value or '').strip()

    def validate_gstin(self, value):
        from billing.gst_utils import validate_gstin_format, GSTIN_INVALID_MSG
        try:
            return validate_gstin_format(value) or ''
        except ValueError as exc:
            raise serializers.ValidationError(str(exc) or GSTIN_INVALID_MSG)
    
    def create(self, validated_data):
        # Remove confirm_password from validated_data
        validated_data.pop('confirm_password')
        
        # Use email as username for simplicity
        validated_data['username'] = validated_data['email']
        
        # Set trial period (14 days from signup)
        trial_end = timezone.now() + timedelta(days=14)
        
        user = User.objects.create_user(
            username=validated_data['username'],
            email=validated_data['email'],
            phone=validated_data['phone'],
            business_name=validated_data['business_name'],
            country=validated_data.get('country', 'IN'),
            gstin=validated_data.get('gstin', ''),
            trn=validated_data.get('trn', ''),
            state=validated_data.get('state'),
            city=validated_data.get('city'),
            password=validated_data['password'],
            trial_ends_at=trial_end
        )
        return user

def _validate_gst_status(attrs, instance=None):
    """UAT P1 #13 rework (Rudra CA): Regular/Composition need a GSTIN; Not registered has none."""
    from billing.gst_status import REGULAR, COMPOSITION, UNREGISTERED
    status = attrs.get('gst_status', getattr(instance, 'gst_status', None))
    country = str(attrs.get('country', getattr(instance, 'country', 'IN')) or 'IN').upper()
    if not status or country != 'IN':
        return attrs
    gstin = str(attrs.get('gstin', getattr(instance, 'gstin', '')) or '').strip()
    if status in (REGULAR, COMPOSITION) and not gstin:
        raise serializers.ValidationError({'gstin': 'GSTIN is required for a GST-registered business '
                                                    '(Regular or Composition).'})
    if status == UNREGISTERED and gstin:
        raise serializers.ValidationError({'gst_status': 'A business that is not registered has no GSTIN. '
                                                         'Remove the GSTIN or choose Regular / Composition.'})
    return attrs


def _require_company_identity(attrs, instance=None, require_all=False):
    """
    UAT P1 item 13 (Rudra CA): a company can't be saved with a blank legal (business) name or
    address. Values are trimmed; on a partial update only the fields sent are checked unless
    require_all is set.
    """
    errors = {}
    for field, label in (('business_name', 'Business (legal) name'), ('business_address', 'Business address')):
        if field in attrs:
            value = (attrs.get(field) or '').strip()
            if not value:
                errors[field] = f'{label} is required.'
            else:
                attrs[field] = value
        elif require_all and not (getattr(instance, field, '') or '').strip():
            errors[field] = f'{label} is required.'
    if errors:
        raise serializers.ValidationError(errors)
    return attrs



class ProfileSetupSerializer(serializers.ModelSerializer):
    """Complete profile setup - done inside the app"""
    
    class Meta:
        model = User
        fields = (
            'first_name', 'last_name', 'business_name', 'business_address', 
            'gstin', 'pan_number', 'gem_id', 'dl_number', 'phone', 'state', 'city',
            'country', 'trn', 'bank_name', 'bank_account_number', 'bank_ifsc_code',
            'bank_branch', 'bank_upi_id', 'bank_qr_code', 'gst_status'
        )
        extra_kwargs = {
            'business_name': {'required': True},
            'business_address': {'required': False},
            'gstin': {'required': False, 'allow_blank': True, 'allow_null': True},
            'pan_number': {'required': False, 'allow_blank': True, 'allow_null': True},
            'gem_id': {'required': False, 'allow_blank': True, 'allow_null': True},
            'dl_number': {'required': False, 'allow_blank': True, 'allow_null': True},
            'state': {'required': False, 'allow_blank': True, 'allow_null': True},
            'city': {'required': False, 'allow_blank': True, 'allow_null': True},
            'country': {'required': False},
            'trn': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_name': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_account_number': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_ifsc_code': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_branch': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_upi_id': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_qr_code': {'required': False, 'allow_blank': True, 'allow_null': True},
        }

    
    def validate(self, attrs):
        attrs = super().validate(attrs)
        _validate_gst_status(attrs, self.instance)
        return _require_company_identity(attrs, self.instance, require_all=True)

    def update(self, instance, validated_data):
        if not validated_data.get('gst_status') and not instance.gst_status \
                and str(validated_data.get('country', instance.country) or 'IN').upper() == 'IN':
            gstin = str(validated_data.get('gstin', instance.gstin) or '').strip()
            validated_data['gst_status'] = 'regular' if gstin else 'unregistered'
        if str(validated_data.get('country', instance.country) or 'IN').upper() == 'IN':
            validated_data['gst_status_confirmed'] = True   # Rudra: setup completion confirms it
        instance = super().update(instance, validated_data)
        # Check if profile should be marked as completed
        instance.mark_profile_completed()
        return instance

class UserProfileSerializer(serializers.ModelSerializer):
    """Full user profile for display"""
    def get_gstin_warning(self, obj):
        # Rudra (#212): flag a saved company GSTIN that fails the check (still accepted).
        from billing.gst_utils import gstin_warning
        return gstin_warning(getattr(obj, 'gstin', None))

    # UAT P1 #13 rework (Rudra CA): GST status and what it drives (see billing/gst_status.py).
    def get_gst_status(self, obj):
        from billing import gst_status as g
        return g.gst_status(obj)

    def get_gst_status_needs_confirmation(self, obj):
        # Rudra (#216): admin banner "Confirm your GST status (Regular / Composition / Not registered)".
        from billing import gst_status as g
        return g.needs_confirmation(obj)

    def get_gst_status_set(self, obj):
        from billing import gst_status as g
        return g.stored_gst_status(obj) is not None

    def get_document_title(self, obj):
        from billing import gst_status as g
        return g.document_title(obj)

    def get_document_declaration(self, obj):
        from billing import gst_status as g
        return g.document_declaration(obj)

    def get_tax_locked(self, obj):
        from billing import gst_status as g
        return g.tax_locked(obj)

    def get_gst_returns_available(self, obj):
        from billing import gst_status as g
        return g.gst_returns_available(obj)

    is_trial_active = serializers.SerializerMethodField()
    profile_completed = serializers.SerializerMethodField()
    can_generate_gst_invoice = serializers.SerializerMethodField()
    gstin_warning = serializers.SerializerMethodField()
    gst_status = serializers.SerializerMethodField()
    gst_status_set = serializers.SerializerMethodField()
    gst_status_needs_confirmation = serializers.SerializerMethodField()
    document_title = serializers.SerializerMethodField()
    document_declaration = serializers.SerializerMethodField()
    tax_locked = serializers.SerializerMethodField()
    gst_returns_available = serializers.SerializerMethodField()
    parent_business_name = serializers.CharField(source='parent.business_name', read_only=True)
    plan_name = serializers.SerializerMethodField()
    plan_code = serializers.SerializerMethodField()
    max_managers = serializers.SerializerMethodField()

    def get_is_trial_active(self, obj):
        return obj.is_trial_active

    def get_profile_completed(self, obj):
        return obj.active_tenant.profile_completed

    def get_can_generate_gst_invoice(self, obj):
        return obj.can_generate_gst_invoice
        
    def get_plan_name(self, obj):
        if is_vip_user(obj):
            return "VIP Lifetime"
        
        plan_code = get_effective_plan_code(obj)
        plan = get_tenant_plan(obj)
        
        if plan:
            return plan.name
            
        # Fallback for trial users or other states without a Plan object
        if plan_code == 'pro':
            return "Pro"
        if plan_code == 'business':
            return "Business"
        return "Starter"

    def get_plan_code(self, obj):
        return get_effective_plan_code(obj)
        
    def get_max_managers(self, obj):
        return get_effective_limit(obj, 'max_team_members', 0)

    class Meta:
        model = User
        fields = (
            'id', 'username', 'email', 'phone', 'first_name', 'last_name',
            'business_name', 'invoice_prefix', 'quotation_prefix', 'delivery_challan_prefix', 'sales_order_prefix', 'business_address', 'gstin', 'business_type', 'pan_number', 'gem_id', 'dl_number', 
            'state', 'city', 'subscription_status',
            'subscription_tier', 'permissions',
            'trial_ends_at', 'profile_completed', 'can_generate_gst_invoice', 'gstin_warning',
            'gst_status', 'gst_status_set', 'gst_status_needs_confirmation', 'document_title', 'document_declaration', 'tax_locked',
            'gst_returns_available',
            'is_trial_active', 'date_joined', 'last_login_at', 'role',
            'parent_business_name', 'plan_name', 'plan_code', 'max_managers',
            'country', 'currency', 'trn', 'is_vat_registered',
            'bank_name', 'bank_account_number', 'bank_ifsc_code', 'bank_branch',
            'bank_upi_id', 'bank_qr_code', 'bank_accounts', 'default_bank_account_sections', 'default_preview_template_sections',
            'auto_round_off',
        )
        read_only_fields = (
            'id', 'username', 'subscription_status', 'subscription_tier', 'permissions', 'trial_ends_at', 
            'profile_completed', 'can_generate_gst_invoice', 'is_trial_active',
            'date_joined', 'last_login_at', 'role'
        )

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        # Synthesize Account 1 from legacy fields if bank_accounts is empty
        if not ret.get('bank_accounts') and (instance.bank_name or instance.bank_account_number):
            ret['bank_accounts'] = [{
                'id': 'bank_acc_1',
                'account_name': 'Primary Account',
                'bank_name': instance.bank_name or '',
                'account_number': instance.bank_account_number or '',
                'ifsc_code': instance.bank_ifsc_code or '',
                'account_holder': instance.business_name or '',
                'branch': instance.bank_branch or '',
                'upi_id': instance.bank_upi_id or '',
                'qr_code': instance.bank_qr_code or '',
                'is_default': True,
            }]
        return ret

class ProfileUpdateSerializer(serializers.ModelSerializer):
    """Comprehensive profile update serializer"""
    current_password = serializers.CharField(write_only=True, required=False, help_text="Required when changing email, password, or bank details")
    new_password = serializers.CharField(write_only=True, required=False, min_length=8)
    confirm_new_password = serializers.CharField(write_only=True, required=False)
    
    class Meta:
        model = User
        fields = [
            'first_name', 'last_name', 'phone', 'business_name', 
            'invoice_prefix', 'quotation_prefix', 'delivery_challan_prefix', 'sales_order_prefix', 'business_address', 'gstin', 'business_type', 'pan_number', 'gem_id', 'dl_number', 
            'state', 'city', 'email', 'current_password',
            'new_password', 'confirm_new_password',
            'country', 'currency', 'trn', 'is_vat_registered',
            'bank_name', 'bank_account_number', 'bank_ifsc_code', 'bank_branch',
            'bank_upi_id', 'bank_qr_code', 'bank_accounts', 'default_bank_account_sections', 'default_preview_template_sections',
            'auto_round_off', 'gst_status',
        ]
        extra_kwargs = {
            'phone': {'required': False},
            'business_name': {'required': False},
            'invoice_prefix': {'required': False},
            'quotation_prefix': {'required': False},
            'sales_order_prefix': {'required': False},
            'email': {'required': False},
            'gstin': {'required': False, 'allow_blank': True, 'allow_null': True},
            'pan_number': {'required': False, 'allow_blank': True, 'allow_null': True},
            'gem_id': {'required': False, 'allow_blank': True, 'allow_null': True},
            'dl_number': {'required': False, 'allow_blank': True, 'allow_null': True},
            'state': {'required': False, 'allow_blank': True, 'allow_null': True},
            'city': {'required': False, 'allow_blank': True, 'allow_null': True},
            'trn': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_name': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_account_number': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_ifsc_code': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_branch': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_upi_id': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_qr_code': {'required': False, 'allow_blank': True, 'allow_null': True},
            'bank_accounts': {'required': False},
            'default_bank_account_sections': {'required': False},
            'default_preview_template_sections': {'required': False},
        }

    def validate_invoice_prefix(self, value):
        normalized = str(value or '').strip().upper()
        return normalized or 'INV'

    def validate_quotation_prefix(self, value):
        normalized = str(value or '').strip().upper()
        return normalized or 'QT'

    def validate_delivery_challan_prefix(self, value):
        normalized = str(value or '').strip().upper()
        return normalized or 'DC'

    def validate_sales_order_prefix(self, value):
        normalized = str(value or '').strip().upper()
        return normalized or 'SO'

    def validate_bank_accounts(self, value):
        if not value:
            return []
        if not isinstance(value, list):
            raise serializers.ValidationError("bank_accounts must be a list of accounts.")
        if len(value) > 3:
            raise serializers.ValidationError("A maximum of 3 bank accounts can be configured.")

        cleaned = []
        for idx, acc in enumerate(value):
            if not isinstance(acc, dict):
                continue
            cleaned_acc = {
                'id': str(acc.get('id') or f'bank_acc_{idx+1}'),
                'account_name': str(acc.get('account_name') or f'Account {idx+1}').strip(),
                'bank_name': str(acc.get('bank_name') or '').strip(),
                'account_number': str(acc.get('account_number') or '').strip(),
                'ifsc_code': str(acc.get('ifsc_code') or '').strip().upper(),
                'account_holder': str(acc.get('account_holder') or '').strip(),
                'branch': str(acc.get('branch') or '').strip(),
                'upi_id': str(acc.get('upi_id') or '').strip(),
                'qr_code': str(acc.get('qr_code') or '').strip(),
                'is_default': bool(acc.get('is_default', False if idx > 0 else True)),
            }
            cleaned.append(cleaned_acc)

        # Ensure at least one account is marked default if list is non-empty
        if cleaned and not any(a.get('is_default') for a in cleaned):
            cleaned[0]['is_default'] = True

        return cleaned
    
    def validate(self, attrs):
        user = self.instance
        _require_company_identity(attrs, user)
        _validate_gst_status(attrs, user)
        
        # Password change validation
        new_password = attrs.get('new_password')
        confirm_new_password = attrs.get('confirm_new_password')
        current_password = attrs.get('current_password')
        
        if new_password:
            if not confirm_new_password:
                raise serializers.ValidationError({
                    'confirm_new_password': 'This field is required when setting a new password.'
                })
            if new_password != confirm_new_password:
                raise serializers.ValidationError({
                    'confirm_new_password': 'New passwords do not match.'
                })
            if not current_password:
                raise serializers.ValidationError({
                    'current_password': 'Current password is required to set a new password.'
                })
            if not user.check_password(current_password):
                raise serializers.ValidationError({
                    'current_password': 'Current password is incorrect.'
                })
        
        # Bank detail change validation — requires current_password
        bank_fields = (
            'bank_name', 'bank_account_number', 'bank_ifsc_code',
            'bank_upi_id', 'bank_qr_code', 'bank_accounts',
        )
        bank_changed = any(
            field in attrs and attrs[field] != getattr(user, field, None)
            for field in bank_fields
        )
        if bank_changed:
            if not current_password:
                raise serializers.ValidationError({
                    'current_password': 'Current password is required to update bank details.'
                })
            if not user.check_password(current_password):
                raise serializers.ValidationError({
                    'current_password': 'Current password is incorrect.'
                })

        # Email change validation (scoped to active_tenant for sub-users; root owners unique among root owners)
        email = attrs.get('email')
        if email:
            email = email.strip().lower()
            attrs['email'] = email
        if email and email != (user.email or '').lower():
            if not current_password:
                raise serializers.ValidationError({
                    'current_password': 'Current password is required to change email.'
                })
            if not user.check_password(current_password):
                raise serializers.ValidationError({
                    'current_password': 'Current password is incorrect.'
                })
            from django.db.models import Q
            tenant = user.active_tenant
            if user.parent_id:
                email_qs = User.objects.filter(Q(id=tenant.id) | Q(parent=tenant), email__iexact=email)
            else:
                email_qs = User.objects.filter(
                    Q(parent__isnull=True) | Q(parent=tenant), email__iexact=email
                )
            if email_qs.exclude(id=user.id).exists():
                raise serializers.ValidationError({
                    'email': 'A user with this email already exists.'
                })
        
        # Phone validation (scoped to active_tenant for sub-users; root owners unique among root owners)
        phone = attrs.get('phone')
        if phone is not None:
            phone = str(phone).strip()
            attrs['phone'] = phone
        if phone and phone != (user.phone or ''):
            from django.db.models import Q
            tenant = user.active_tenant
            if user.parent_id:
                phone_qs = User.objects.filter(Q(id=tenant.id) | Q(parent=tenant), phone=phone)
            else:
                phone_qs = User.objects.filter(
                    Q(parent__isnull=True) | Q(parent=tenant), phone=phone
                )
            if phone_qs.exclude(id=user.id).exists():
                raise serializers.ValidationError({
                    'phone': 'A user with this phone number already exists.'
                })
        
        # TRN Validation
        country = attrs.get('country', user.country)
        trn = attrs.get('trn', user.trn)
        
        if country == 'AE' and trn:
            if len(str(trn)) != 15 or not str(trn).isdigit():
                raise serializers.ValidationError({
                    'trn': 'UAE Tax Registration Number (TRN) must be exactly 15 digits.'
                })
        # GSTIN format + state mismatch validation
        gstin = attrs.get('gstin', getattr(user, 'gstin', ''))
        state = attrs.get('state', getattr(user, 'state', ''))
        if gstin:
            from billing.gst_utils import validate_gstin_format, GSTIN_INVALID_MSG, validate_gstin_state_match
            try:
                gstin = validate_gstin_format(gstin, pan=attrs.get('pan_number') or None,
                                              legacy=getattr(user, 'gstin', None))
                attrs['gstin'] = gstin
            except ValueError as exc:
                raise serializers.ValidationError({
                    'gstin': str(exc) or GSTIN_INVALID_MSG
                })
            if state:
                is_valid, _gstin_code, _state_code, err_msg = validate_gstin_state_match(gstin, state)
                if not is_valid:
                    raise serializers.ValidationError({
                        'gstin': err_msg or "GSTIN state code does not match the selected company state."
                    })
        
        return attrs
    
    def update(self, instance, validated_data):
        # Rudra (#216): an admin saving the GST status confirms it (dismisses the banner).
        if validated_data.get('gst_status'):
            validated_data['gst_status_confirmed'] = True
        # Remove password fields from validated_data for normal update
        current_password = validated_data.pop('current_password', None)
        new_password = validated_data.pop('new_password', None)
        confirm_new_password = validated_data.pop('confirm_new_password', None)
        
        # Update regular fields
        instance = super().update(instance, validated_data)

        # Synchronize default/first bank account to legacy fields for 100% backward compatibility
        bank_accounts = validated_data.get('bank_accounts')
        if bank_accounts is not None:
            default_acc = next((a for a in bank_accounts if a.get('is_default')), None)
            if not default_acc and bank_accounts:
                default_acc = bank_accounts[0]
            if default_acc:
                instance.bank_name = default_acc.get('bank_name', '')
                instance.bank_account_number = default_acc.get('account_number', '')
                instance.bank_ifsc_code = default_acc.get('ifsc_code', '')
                instance.bank_branch = default_acc.get('branch', '')
                instance.bank_upi_id = default_acc.get('upi_id', '')
                if default_acc.get('qr_code'):
                    instance.bank_qr_code = default_acc.get('qr_code')
                instance.save(update_fields=[
                    'bank_name', 'bank_account_number', 'bank_ifsc_code',
                    'bank_branch', 'bank_upi_id', 'bank_qr_code'
                ])
        
        # Handle password change
        if new_password:
            instance.set_password(new_password)
            instance.save(update_fields=['password'])
        
        # Handle email change (update username too)
        if 'email' in validated_data:
            instance.username = instance.email
            instance.save(update_fields=['username'])
            
        return instance
        


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    tenant_id = serializers.CharField(required=False, allow_blank=True, write_only=True)

    def validate(self, attrs):
        from django.db.models import Q
        from rest_framework.exceptions import AuthenticationFailed

        tenant_id = (attrs.pop('tenant_id', None) or self.initial_data.get('tenant_id') or '').strip()
        identifier = (attrs.get(self.username_field) or self.initial_data.get('email') or '').strip()
        password = attrs.get('password') or ''

        if identifier:
            # First check exact username match if no tenant_id filter is needed
            if not tenant_id:
                exact_user = User.objects.filter(username=identifier, is_active=True).first()
                if exact_user and exact_user.check_password(password):
                    attrs[self.username_field] = exact_user.username
                    return super().validate(attrs)

            qs = User.objects.filter(email__iexact=identifier, is_active=True).select_related('parent')
            if tenant_id:
                qs = qs.filter(Q(id=tenant_id, parent__isnull=True) | Q(parent_id=tenant_id))

            matches = [u for u in qs if u.check_password(password)]
            if not matches:
                raise AuthenticationFailed(
                    self.error_messages['no_active_account'],
                    'no_active_account',
                )
            if len(matches) == 1:
                attrs[self.username_field] = matches[0].username
                return super().validate(attrs)

            return {
                'requires_workspace_selection': True,
                'workspaces': [
                    {
                        'tenant_id': str(u.active_tenant.id),
                        'business_name': u.active_tenant.business_name or u.active_tenant.username,
                        'role': u.role,
                    }
                    for u in matches
                ],
            }

        return super().validate(attrs)

    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)
        # Add custom claims if needed
        token['username'] = user.username
        token['email'] = user.email
        token['role'] = user.role
        return token

class TeamMemberSerializer(serializers.ModelSerializer):
    """Admin-only serializer for spawning Team Members (Managers, Salesmen)"""
    password = serializers.CharField(write_only=True, min_length=8, required=False, allow_blank=True)
    display_name = serializers.CharField(read_only=True, required=False)
    is_portal_employee = serializers.SerializerMethodField()
    
    class Meta:
        model = User
        fields = ('id', 'email', 'first_name', 'last_name', 'phone', 'role', 'permissions', 'password', 'date_joined', 'display_name', 'is_portal_employee')
        read_only_fields = ('id', 'date_joined', 'display_name', 'is_portal_employee')

    def get_is_portal_employee(self, obj):
        return (obj.role or '').lower() == 'employee' or obj.employee_profile.exists()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        is_portal = (instance.role or '').lower() == 'employee' or instance.employee_profile.exists()
        if is_portal:
            data['role'] = 'employee'
            data['is_portal_employee'] = True
        first_name = (data.get('first_name') or '').strip()
        last_name = (data.get('last_name') or '').strip()
        display_name = f"{first_name} {last_name}".strip()
        if not display_name:
            emp = getattr(instance, 'employee_profile', None)
            if emp is not None:
                emp_obj = emp.first() if hasattr(emp, 'first') else emp
                if emp_obj and getattr(emp_obj, 'full_name', None):
                    display_name = emp_obj.full_name.strip()
                    parts = display_name.split(maxsplit=1)
                    if not first_name:
                        data['first_name'] = parts[0]
                    if not last_name and len(parts) > 1:
                        data['last_name'] = parts[1]
        data['display_name'] = display_name or instance.email
        return data
        
    def validate_email(self, value):
        from django.db.models import Q
        v = (value or '').strip().lower()
        request = self.context.get('request')
        tenant = getattr(request.user, 'active_tenant', request.user) if request and getattr(request, 'user', None) else None
        if tenant is not None:
            qs = User.objects.filter(Q(id=tenant.id) | Q(parent=tenant), email__iexact=v)
        else:
            qs = User.objects.filter(email__iexact=v)
        if self.instance:
            qs = qs.exclude(id=self.instance.id)
        if qs.exists():
            raise serializers.ValidationError("An account with this email already exists in your workspace.")
        return v

    def validate_role(self, value):
        if (value or '').strip().lower() == 'admin':
            raise serializers.ValidationError("Cannot assign admin role to team members.")
        return value

    def validate_permissions(self, value):
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError("Permissions must be a JSON object.")
        allowed_wh = value.get('allowed_warehouses')
        if allowed_wh is not None:
            if not isinstance(allowed_wh, list):
                raise serializers.ValidationError("allowed_warehouses must be a list of warehouse IDs.")
            cleaned_ids = [str(w).strip() for w in allowed_wh if str(w).strip()]
            request = self.context.get('request')
            tenant = getattr(request.user, 'active_tenant', request.user) if request and getattr(request, 'user', None) else None
            if tenant and cleaned_ids:
                from inventory.models import Warehouse
                valid_ids = {
                    str(wid)
                    for wid in Warehouse.objects.filter(created_by=tenant, id__in=cleaned_ids).values_list('id', flat=True)
                }
                invalid = [wid for wid in cleaned_ids if wid not in valid_ids]
                if invalid:
                    raise serializers.ValidationError("One or more selected warehouses do not belong to your workspace.")
            value = {**value, 'allowed_warehouses': cleaned_ids}
        return value

    def _write_team_audit(self, action, member, changes=None):
        try:
            from audit_log.models import AuditLog
            from audit_log.signals import get_client_ip
            request = self.context.get('request')
            actor = request.user if request else None
            tenant = getattr(actor, 'active_tenant', actor) if actor else None
            AuditLog.objects.create(
                tenant=tenant,
                user=actor,
                user_email=getattr(actor, 'email', '') or '',
                action=action,
                model_name='User',
                object_id=str(member.id),
                object_repr=str(member),
                changes=changes or {},
                ip_address=get_client_ip(request) if request else None,
            )
        except Exception:
            pass

    # UAT P1 #11: least-access default. A team member created without an
    # explicit role becomes a self-service Employee, never Admin/Manager.
    DEFAULT_TEAM_ROLE = 'employee'

    def create(self, validated_data):
        admin_user = self.context['request'].user
        
        # Enforce that the creator is an Admin (root tenant owner)
        if admin_user.role != 'admin' or admin_user.parent_id is not None:
            raise serializers.ValidationError("Only root Admins can spawn team members.")
            
        if not validated_data.get('role') or 'role' not in self.initial_data:
            validated_data['role'] = self.DEFAULT_TEAM_ROLE
        if (validated_data.get('role') or '').lower() == 'admin':
            raise serializers.ValidationError({'role': 'Cannot assign admin role to team members.'})

        parent = admin_user.active_tenant
        email = validated_data['email'].strip().lower()
        validated_data['email'] = email
        validated_data['username'] = f"{parent.id}:{email}"
        password = validated_data.pop('password', None)
        if not password:
            raise serializers.ValidationError({'password': 'Password is required when creating a team member.'})
        
        member = User.objects.create_user(
            parent=parent,
            **validated_data
        )
        member.set_password(password)
        member.save()
        self._write_team_audit('UPDATE', member, {'event': 'role_change',
            'field': 'role', 'old': None, 'new': member.role,
        })
        # AuditLog CREATE is written by the global post_save signal — avoid double-logging here.
        return member

    def update(self, instance, validated_data):
        password = validated_data.pop('password', None)
        old_role = instance.role
        if 'role' in validated_data and (validated_data['role'] or '').lower() == 'admin':
            raise serializers.ValidationError({'role': 'Cannot promote a team member to admin.'})
        if 'email' in validated_data:
            new_email = validated_data['email'].strip().lower()
            validated_data['email'] = new_email
            tenant = instance.active_tenant
            validated_data['username'] = f"{tenant.id}:{new_email}" if instance.parent_id else new_email
        if 'role' in validated_data and validated_data['role'] != old_role:
            instance._role_change_audited = True  # generic signal skips the role field
        instance = super().update(instance, validated_data)
        if 'role' in validated_data and validated_data['role'] != old_role:
            # UAT P1 #11: every role change is audit-logged (who, when, old, new).
            self._write_team_audit('UPDATE', instance, {'event': 'role_change',
                'field': 'role', 'old': old_role, 'new': instance.role,
            })
        if password:
            instance.set_password(password)
            instance.save()
        # AuditLog UPDATE is written by the global post_save signal — avoid double-logging here.
        return instance