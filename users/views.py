from django.shortcuts import render
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from rest_framework.throttling import AnonRateThrottle
from django.db import IntegrityError, transaction
from .serializers import (
    QuickSignupSerializer, ProfileSetupSerializer, UserProfileSerializer, 
    ProfileUpdateSerializer, CustomTokenObtainPairSerializer
)
from rest_framework_simplejwt.views import TokenObtainPairView
from django.utils import timezone
from datetime import timedelta
from django.contrib.auth.tokens import default_token_generator
from django.contrib.auth import get_user_model
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from django.utils.encoding import force_bytes, force_str
from django.conf import settings
from .tasks import send_async_email
from django.core.cache import cache
from django.contrib.auth.hashers import make_password
import secrets
import hashlib
import hmac
from drf_yasg.utils import swagger_auto_schema
from drf_yasg import openapi
from subscription.services import get_effective_limit, get_limit_exceeded_reason

class RegisterRateThrottle(AnonRateThrottle):
    rate = '5/min'  # Limit registration attempts


class OtpRateThrottle(AnonRateThrottle):
    rate = '10/min'


SIGNUP_OTP_TTL_SECONDS = 10 * 60
FORGOT_OTP_TTL_SECONDS = 10 * 60


def _normalize_email(value: str) -> str:
    return str(value or '').strip().lower()


def _otp_hash(email: str, purpose: str, otp: str) -> str:
    base = f"{purpose}:{_normalize_email(email)}:{otp}:{settings.SECRET_KEY}"
    return hashlib.sha256(base.encode('utf-8')).hexdigest()


def _generate_otp() -> str:
    return f"{secrets.randbelow(900000) + 100000:06d}"


def _signup_pending_key(email: str) -> str:
    return f"auth:signup:pending:{_normalize_email(email)}"


def _signup_otp_key(email: str) -> str:
    return f"auth:signup:otp:{_normalize_email(email)}"


def _forgot_otp_key(email: str) -> str:
    return f"auth:forgot:otp:{_normalize_email(email)}"


def _send_otp_email(email: str, otp: str, subject: str, intro: str, user_id=None) -> None:
    body = (
        f"Hello,\n\n"
        f"{intro}\n\n"
        f"Your OTP is: {otp}\n"
        f"This OTP is valid for 10 minutes.\n"
        f"If you did not request this, please ignore this email.\n\n"
        f"Regards,\n"
        f"Cenvora Team"
    )
    send_async_email.delay(
        subject=subject,
        message=body,
        recipient_list=[email],
        force_cenvora_branding=True,
        user_id=user_id,
    )

# Create your views here.

@swagger_auto_schema(
    method='post',
    request_body=QuickSignupSerializer,
    responses={201: openapi.Response(
        description="User registered successfully - minimal friction signup",
        examples={
            "application/json": {
                "success": True,
                "message": "Account created successfully! Welcome to Cenvoras.",
                "user": {
                    "id": "uuid",
                    "email": "user@example.com",
                    "business_name": "My Shop",
                    "trial_ends_at": "2025-11-01T10:00:00Z",
                    "profile_completed": False
                },
                "next_step": "Complete your profile to start creating GST-compliant invoices"
            }
        }
    ), 400: openapi.Response(
        description="Validation error",
        examples={
            "application/json": {
                "success": False,
                "errors": {
                    "email": ["Email already registered"]
                }
            }
        }
    )}
)
@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([RegisterRateThrottle])
def quick_signup_view(request):
    """
    🚀 CENVORAS QUICK SIGNUP - Minimal Friction Onboarding
    
    Only asks for essential fields:
    - Email (login)
    - Password (security)
    - Phone (recovery + invoices)
    - Business Name (appears on invoices)
    - GST Number (optional - for GST-compliant invoices)
    
    Everything else can be completed later in profile setup!
    """
    otp = str(request.data.get('otp', '')).strip()
    email = _normalize_email(request.data.get('email'))

    # Step 1: request OTP
    if not otp:
        serializer = QuickSignupSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({
                'success': False,
                'errors': serializer.errors
            }, status=status.HTTP_400_BAD_REQUEST)

        validated = serializer.validated_data
        normalized_email = _normalize_email(validated['email'])
        generated_otp = _generate_otp()

        pending_payload = {
            'email': normalized_email,
            'username': normalized_email,
            'phone': validated['phone'],
            'business_name': validated['business_name'],
            'gstin': validated.get('gstin', ''),
            'state': validated.get('state'),
            'city': validated.get('city'),
            'selected_product': str(request.data.get('selected_product') or 'erp').strip().lower(),
            'password_hash': make_password(validated['password']),
            'requested_at': timezone.now().isoformat(),
        }

        cache.set(_signup_pending_key(normalized_email), pending_payload, timeout=SIGNUP_OTP_TTL_SECONDS)
        cache.set(
            _signup_otp_key(normalized_email),
            {
                'hash': _otp_hash(normalized_email, 'signup', generated_otp),
                'attempts': 0,
            },
            timeout=SIGNUP_OTP_TTL_SECONDS,
        )

        _send_otp_email(
            normalized_email,
            generated_otp,
            subject='Verify your Cenvora signup OTP',
            intro='Use the OTP below to complete your Cenvora account signup.',
        )

        return Response({
            'success': True,
            'otp_required': True,
            'message': 'OTP sent to your email. Please verify to complete signup.',
            'expires_in_seconds': SIGNUP_OTP_TTL_SECONDS,
        }, status=status.HTTP_200_OK)

    # Step 2: verify OTP + create account
    if not email:
        return Response({'success': False, 'error': 'Email is required with OTP verification.'}, status=status.HTTP_400_BAD_REQUEST)

    otp_record = cache.get(_signup_otp_key(email)) or {}
    pending = cache.get(_signup_pending_key(email))
    if not otp_record or not pending:
        return Response({'success': False, 'error': 'OTP expired or invalid. Please request a new OTP.'}, status=status.HTTP_400_BAD_REQUEST)

    attempts = int(otp_record.get('attempts', 0))
    if attempts >= 5:
        cache.delete(_signup_otp_key(email))
        cache.delete(_signup_pending_key(email))
        return Response({'success': False, 'error': 'Too many invalid attempts. Please request a new OTP.'}, status=status.HTTP_429_TOO_MANY_REQUESTS)

    expected_hash = str(otp_record.get('hash', ''))
    provided_hash = _otp_hash(email, 'signup', otp)
    if not expected_hash or not hmac.compare_digest(expected_hash, provided_hash):
        otp_record['attempts'] = attempts + 1
        cache.set(_signup_otp_key(email), otp_record, timeout=SIGNUP_OTP_TTL_SECONDS)
        return Response({'success': False, 'error': 'Invalid OTP.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        with transaction.atomic():
            User = get_user_model()
            phone = str(pending.get('phone') or '').strip()
            if User.objects.filter(email__iexact=email, parent__isnull=True).exists() or (
                phone and User.objects.filter(phone=phone, parent__isnull=True).exists()
            ):
                return Response({
                    'success': False,
                    'error': 'Unable to register with these details. Please sign in or reset your password.'
                }, status=status.HTTP_400_BAD_REQUEST)

            trial_end = timezone.now() + timedelta(days=14)
            user = User.objects.create(
                username=pending['username'],
                email=pending['email'],
                phone=pending['phone'],
                business_name=pending['business_name'],
                gstin=pending.get('gstin', ''),
                state=pending.get('state'),
                city=pending.get('city'),
                trial_ends_at=trial_end,
                password=pending['password_hash'],
                last_login_at=timezone.now(),
            )

            from subscription.services import assign_trial_entitlements
            assign_trial_entitlements(user, pending.get('selected_product', 'erp'))

            cache.delete(_signup_otp_key(email))
            cache.delete(_signup_pending_key(email))

            user_data = UserProfileSerializer(user).data
            return Response({
                'success': True,
                'message': 'Account created successfully! Welcome to Cenvoras.',
                'user': user_data,
                'next_step': 'Complete your profile to start creating GST-compliant invoices',
                'trial_info': {
                    'trial_active': user.is_trial_active,
                    'trial_ends_at': user.trial_ends_at,
                    'days_remaining': (user.trial_ends_at - timezone.now()).days if user.trial_ends_at else 14
                }
            }, status=status.HTTP_201_CREATED)
    except IntegrityError:
        return Response({
            'success': False,
            'error': 'A user with this email or phone already exists.'
        }, status=status.HTTP_400_BAD_REQUEST)
    except Exception:
        return Response({
            'success': False,
            'error': 'Registration failed. Please try again later.'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class CustomTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer

    def post(self, request, *args, **kwargs):
        response = super().post(request, *args, **kwargs)
        if response.status_code == 200 and isinstance(response.data, dict) and 'access' in response.data:
            from audit_log.models import AuditLog
            from django.contrib.auth import get_user_model
            from django.db.models import Q
            User = get_user_model()
            identifier = (request.data.get('username') or request.data.get('email') or '').strip()
            tenant_id = (request.data.get('tenant_id') or '').strip()
            qs = User.objects.filter(Q(username=identifier) | Q(email__iexact=identifier), is_active=True)
            if tenant_id:
                qs = qs.filter(Q(id=tenant_id, parent__isnull=True) | Q(parent_id=tenant_id))
            user = qs.first()
            if user:
                from subscription.services import get_tenant_entitlements
                target_surface = str(request.data.get('target_surface') or '').strip().lower()
                entitlements = get_tenant_entitlements(user)
                if target_surface == 'crm' and not entitlements.get('has_crm'):
                    return Response(
                        {
                            'code': 'CRM_UPGRADE_REQUIRED',
                            'error': 'Your account only includes Cenvora ERP. Upgrade to ERP + CRM Bundle to access Cenvora CRM.',
                        },
                        status=status.HTTP_403_FORBIDDEN,
                    )
                if target_surface == 'erp' and not entitlements.get('has_erp'):
                    return Response(
                        {
                            'code': 'ERP_UPGRADE_REQUIRED',
                            'error': 'Your account only includes Cenvora CRM. Upgrade to ERP + CRM Bundle to access Cenvora ERP.',
                        },
                        status=status.HTTP_403_FORBIDDEN,
                    )

                from audit_log.signals import get_client_ip
                AuditLog.objects.create(
                    tenant=user.active_tenant,
                    user=user,
                    user_email=user.email,
                    action='LOGIN',
                    model_name='User',
                    object_id=str(user.id),
                    object_repr=str(user),
                    ip_address=get_client_ip(request)
                )
                response.data['entitlements'] = entitlements
                if target_surface == 'crm':
                    import secrets
                    handoff_code = secrets.token_urlsafe(32)
                    cache.set(f'auth:handoff:{handoff_code}', str(user.id), timeout=60)
                    response.data['handoff_code'] = handoff_code
        return response

@swagger_auto_schema(
    method='get',
    responses={200: openapi.Response(
        description="Complete user profile with business details and subscription info",
        examples={
            "application/json": {
                "success": True,
                "profile": {
                    "id": "uuid",
                    "email": "user@example.com",
                    "business_name": "My Shop",
                    "phone": "9876543210",
                    "first_name": "John",
                    "last_name": "Doe",
                    "gstin": "29ABCDE1234F1Z5",
                    "business_address": "123 Main St, City",
                    "subscription_status": "trial",
                    "trial_ends_at": "2025-11-01T10:00:00Z",
                    "profile_completed": True,
                    "can_generate_gst_invoice": True,
                    "is_trial_active": True
                },
                "setup_progress": {
                    "signup_completed": True,
                    "profile_completed": True,
                    "can_create_invoices": True,
                    "can_create_gst_invoices": True,
                    "completion_percentage": 100,
                    "next_steps": []
                },
                "account_stats": {
                    "days_since_signup": 5,
                    "trial_days_remaining": 25,
                    "total_invoices": 0,
                    "total_customers": 0
                }
            }
        }
    )}
)
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def view_profile(request):
    """
    👤 VIEW PROFILE - Get complete user profile with business and subscription details
    
    Returns comprehensive profile information including:
    - Personal & business details
    - Subscription status & trial info
    - Profile completion status
    - Account capabilities
    - Usage statistics
    """
    user = request.user
    tenant = user.active_tenant
    user.last_login_at = timezone.now()
    user.save(update_fields=['last_login_at'])

    if user.role == 'employee':
        from hr.models import Employee
        emp = Employee.objects.filter(tenant=tenant, user=user).first()
        if emp:
            needs_save = False
            if not user.first_name and emp.full_name:
                parts = emp.full_name.strip().split(' ', 1)
                user.first_name = parts[0]
                if len(parts) > 1 and not user.last_name:
                    user.last_name = parts[1]
                needs_save = True
            if not user.phone and emp.personal_phone:
                user.phone = emp.personal_phone
                needs_save = True
            if needs_save:
                user.save(update_fields=['first_name', 'last_name', 'phone'])
    
    # Calculate profile completion percentage (never 100% without business address)
    total_fields = 7  # email, phone, business_name, first_name, last_name, business_address, gstin
    completed_fields = 0
    
    if (user.email or '').strip(): completed_fields += 1
    if (user.phone or '').strip(): completed_fields += 1
    if (tenant.business_name or '').strip(): completed_fields += 1
    if (user.first_name or '').strip(): completed_fields += 1
    if (user.last_name or '').strip(): completed_fields += 1
    from users.address_utils import is_meaningful_address
    has_address = is_meaningful_address(tenant.business_address)
    if has_address: completed_fields += 1
    if (tenant.gstin or '').strip(): completed_fields += 1
    
    completion_percentage = int((completed_fields / total_fields) * 100)
    # Address is required for 100% — never report complete without a real address
    if not has_address:
        completion_percentage = min(completion_percentage, 85)
        if tenant.profile_completed:
            tenant.profile_completed = False
            tenant.save(update_fields=['profile_completed'])
    else:
        # Keep flag aligned with required business fields
        tenant.mark_profile_completed()
        if not tenant.profile_completed:
            completion_percentage = min(completion_percentage, 99)
    
    # Calculate account stats
    days_since_signup = (timezone.now() - user.date_joined).days
    trial_days_remaining = 0
    if tenant.trial_ends_at and tenant.is_trial_active:
        trial_days_remaining = (tenant.trial_ends_at - timezone.now()).days
    
    # Get usage stats (you can expand this)
    from billing.models import SalesInvoice, Customer
    total_invoices = SalesInvoice.objects.filter(created_by=tenant).count()
    total_customers = Customer.objects.filter(created_by=tenant).count()
    
    serializer = UserProfileSerializer(user)
    tenant_serializer = UserProfileSerializer(tenant)
    billing_profile_data = (
        {'business_name': tenant.business_name}
        if user.role == 'employee'
        else tenant_serializer.data
    )
    return Response({
        'success': True,
        'profile': serializer.data,
        'billing_profile': billing_profile_data,
        'setup_progress': {
            'signup_completed': True,
            'profile_completed': tenant.profile_completed,
            'can_create_invoices': bool(tenant.business_name),
            'can_create_gst_invoices': tenant.can_generate_gst_invoice,
            'completion_percentage': completion_percentage,
            'next_steps': _get_profile_next_steps(tenant)
        },
        'account_stats': {
            'days_since_signup': days_since_signup,
            'trial_days_remaining': max(0, trial_days_remaining),
            'total_invoices': total_invoices,
            'total_customers': total_customers
        }
    })

@swagger_auto_schema(
    method='put',
    request_body=ProfileUpdateSerializer,
    responses={200: openapi.Response(
        description="Profile updated successfully",
        examples={
            "application/json": {
                "success": True,
                "message": "Profile updated successfully",
                "profile": {
                    "id": "uuid",
                    "email": "updated@example.com",
                    "business_name": "Updated Shop Name",
                    "phone": "9876543210",
                    "first_name": "John",
                    "last_name": "Doe",
                    "gstin": "29ABCDE1234F1Z5",
                    "business_address": "123 Updated St, City"
                },
                "changes_made": ["business_name", "first_name"],
                "capabilities": {
                    "can_create_basic_invoices": True,
                    "can_create_gst_invoices": True,
                    "profile_completed": True
                }
            }
        }
    ), 400: openapi.Response(
        description="Validation error",
        examples={
            "application/json": {
                "success": False,
                "errors": {
                    "email": ["A user with this email already exists"],
                    "current_password": ["Current password is incorrect"]
                }
            }
        }
    )}
)
@api_view(['PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def update_profile(request):
    """
    ✏️ UPDATE PROFILE - Comprehensive profile update with validation
    
    Allows updating:
    - Personal info (first_name, last_name)
    - Contact info (phone, email - requires current password)
    - Business details (business_name, business_address, gstin)
    - Password (requires current password + confirmation)
    
    Security features:
    - Current password required for email/password changes
    - Email uniqueness validation
    - Phone uniqueness validation
    - Password confirmation matching
    """
    user = request.user
    company_fields = {
        'business_name', 'business_address', 'gstin', 'pan_number', 'gem_id',
        'dl_number', 'trn', 'country', 'currency', 'state', 'city',
        'bank_name', 'bank_account_number', 'bank_ifsc_code', 'bank_branch',
        'bank_upi_id', 'bank_qr_code', 'bank_accounts', 'gst_status',
        'business_type', 'invoice_prefix', 'quotation_prefix',
        'delivery_challan_prefix', 'sales_order_prefix', 'auto_round_off',
        'is_vat_registered',
    }
    if (user.role != 'admin' or user.parent_id is not None) and any(
        field in request.data for field in company_fields
    ):
        return Response(
            {'success': False, 'error': 'Only the root tenant admin can update company profile details.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    
    # Track what fields are being changed
    original_data = {
        'email': user.email,
        'phone': user.phone,
        'business_name': user.business_name,
        'invoice_prefix': user.invoice_prefix,
        'quotation_prefix': user.quotation_prefix,
        'delivery_challan_prefix': user.delivery_challan_prefix,
        'sales_order_prefix': user.sales_order_prefix,
        'first_name': user.first_name,
        'last_name': user.last_name,
        'business_address': user.business_address,
        'gstin': user.gstin,
        'gem_id': user.gem_id,
        'dl_number': user.dl_number,
    }
    
    # Treat PUT as partial as well, since frontend sends only editable fields.
    serializer = ProfileUpdateSerializer(user, data=request.data, partial=(request.method in ['PATCH', 'PUT']))
    
    if serializer.is_valid():
        updated_user = serializer.save()
        
        # Determine what changed
        changes_made = []
        new_data = {
            'email': updated_user.email,
            'phone': updated_user.phone,
            'business_name': updated_user.business_name,
            'invoice_prefix': updated_user.invoice_prefix,
            'quotation_prefix': updated_user.quotation_prefix,
            'delivery_challan_prefix': updated_user.delivery_challan_prefix,
            'sales_order_prefix': updated_user.sales_order_prefix,
            'first_name': updated_user.first_name,
            'last_name': updated_user.last_name,
            'business_address': updated_user.business_address,
            'gstin': updated_user.gstin,
            'gem_id': updated_user.gem_id,
            'dl_number': updated_user.dl_number,
        }
        
        for field, old_value in original_data.items():
            if old_value != new_data[field]:
                changes_made.append(field)
        
        # Check for password change
        if 'new_password' in request.data:
            changes_made.append('password')

        if updated_user.role == 'employee':
            from hr.models import Employee
            emp = Employee.objects.filter(tenant=updated_user.active_tenant, user=updated_user).first()
            if emp:
                emp_updated = False
                if 'phone' in changes_made:
                    emp.personal_phone = updated_user.phone
                    emp_updated = True
                if 'first_name' in changes_made or 'last_name' in changes_made:
                    emp.full_name = f"{updated_user.first_name} {updated_user.last_name}".strip()
                    emp_updated = True
                if emp_updated:
                    emp.save(update_fields=['personal_phone', 'full_name'])
        
        # Determine new capabilities
        can_create_basic_invoices = bool(updated_user.business_name)
        can_create_gst_invoices = updated_user.can_generate_gst_invoice
        
        # Generate success message
        if changes_made:
            message = f"Profile updated successfully. Changed: {', '.join(changes_made)}"
        else:
            message = "No changes were made to your profile"
        
        return Response({
            'success': True,
            'message': message,
            'profile': UserProfileSerializer(updated_user).data,
            'changes_made': changes_made,
            'capabilities': {
                'can_create_basic_invoices': can_create_basic_invoices,
                'can_create_gst_invoices': can_create_gst_invoices,
                'profile_completed': updated_user.profile_completed
            }
        })
    
    return Response({
        'success': False,
        'message': 'Profile update validation failed',
        'errors': serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)

@swagger_auto_schema(
    method='put',
    request_body=ProfileSetupSerializer,
    responses={200: openapi.Response(
        description="Profile setup completed",
        examples={
            "application/json": {
                "success": True,
                "message": "Profile updated successfully",
                "profile_completed": True,
                "can_generate_gst_invoice": True
            }
        }
    )}
)
@api_view(['PUT', 'PATCH'])
@permission_classes([IsAuthenticated])
def profile_setup_view(request):
    """
    📋 PROFILE SETUP - Complete business details inside the app
    
    This is Step 2 after quick signup. Users can complete:
    - Full name (first_name, last_name)
    - Complete business address (required for invoices)
    - GST number (if not provided during signup)
    - Phone update if needed
    """
    user = request.user
    if user.role != 'admin' or user.parent_id is not None:
        return Response(
            {'success': False, 'error': 'Only the root tenant admin can complete company profile setup.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    serializer = ProfileSetupSerializer(user, data=request.data, partial=(request.method == 'PATCH'))
    
    if serializer.is_valid():
        serializer.save()
        
        # Check what the user can now do
        can_create_basic_invoices = bool(user.business_name)
        can_create_gst_invoices = user.can_generate_gst_invoice
        
        next_steps = []
        if not user.business_address:
            next_steps.append("Add business address to generate invoices")
        if not user.gstin:
            next_steps.append("Add GST number for GST-compliant invoices")
        if not next_steps:
            next_steps.append("Your profile is complete! Start creating invoices.")
        
        return Response({
            'success': True,
            'message': 'Profile updated successfully',
            'profile': UserProfileSerializer(user).data,
            'capabilities': {
                'can_create_basic_invoices': can_create_basic_invoices,
                'can_create_gst_invoices': can_create_gst_invoices,
                'profile_completed': user.profile_completed
            },
            'next_steps': next_steps
        })
    
    return Response({
        'success': False,
        'errors': serializer.errors
    }, status=status.HTTP_400_BAD_REQUEST)

def _get_profile_next_steps(user):
    """Helper function to determine what user should do next"""
    from users.address_utils import is_meaningful_address
    steps = []
    
    if not (user.business_name or '').strip():
        steps.append("Add business/shop name")
    if not is_meaningful_address(user.business_address):
        steps.append("Add a real business address for invoice generation")
    if not user.gstin:
        steps.append("Add GST number for tax-compliant invoices (optional)")
    if not (user.first_name and user.last_name):
        steps.append("Complete your full name")
    
    # Never claim complete while profile_completed is false (e.g. placeholder address)
    if not steps and getattr(user, 'profile_completed', False):
        steps.append("Profile complete! Start managing your business.")
    elif not steps:
        steps.append("Finish required business details to complete your profile")
    
    return steps

@swagger_auto_schema(
    method='post',
    request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        required=['email'],
        properties={
            'email': openapi.Schema(type=openapi.TYPE_STRING, description='User email')
        }
    ),
    responses={200: openapi.Response(
        description="Password reset link sent",
        examples={
            "application/json": {
                "message": "Password reset link sent."
            }
        }
    )}
)
@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([OtpRateThrottle])
def password_reset_request_view(request):
    email = _normalize_email(request.data.get('email'))
    if not email:
        return Response({'error': 'Email is required.'}, status=status.HTTP_400_BAD_REQUEST)
    User = get_user_model()

    otp = _generate_otp()
    cache.set(
        _forgot_otp_key(email),
        {
            'hash': _otp_hash(email, 'forgot', otp),
            'attempts': 0,
        },
        timeout=FORGOT_OTP_TTL_SECONDS,
    )

    user = User.objects.filter(email__iexact=email, is_active=True).first()
    if user:
        _send_otp_email(
            email,
            otp,
            subject='Cenvora password reset OTP',
            intro='Use the OTP below to reset your Cenvora account password.',
            user_id=str(user.id),
        )
    return Response({'message': 'Password reset OTP sent.'})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([OtpRateThrottle])
def password_reset_otp_confirm_view(request):
    email = _normalize_email(request.data.get('email'))
    otp = str(request.data.get('otp', '')).strip()
    password = request.data.get('password')

    if not email or not otp or not password:
        return Response({'error': 'email, otp and password are required.'}, status=status.HTTP_400_BAD_REQUEST)

    otp_record = cache.get(_forgot_otp_key(email)) or {}
    if not otp_record:
        return Response({'error': 'OTP expired or invalid. Please request a new OTP.'}, status=status.HTTP_400_BAD_REQUEST)

    attempts = int(otp_record.get('attempts', 0))
    if attempts >= 5:
        cache.delete(_forgot_otp_key(email))
        return Response({'error': 'Too many invalid attempts. Please request a new OTP.'}, status=status.HTTP_429_TOO_MANY_REQUESTS)

    expected_hash = str(otp_record.get('hash', ''))
    provided_hash = _otp_hash(email, 'forgot', otp)
    if not expected_hash or not hmac.compare_digest(expected_hash, provided_hash):
        otp_record['attempts'] = attempts + 1
        cache.set(_forgot_otp_key(email), otp_record, timeout=FORGOT_OTP_TTL_SECONDS)
        return Response({'error': 'Invalid OTP.'}, status=status.HTTP_400_BAD_REQUEST)

    User = get_user_model()
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.db.models import Q

    tenant_id = (request.data.get('tenant_id') or '').strip()
    qs = User.objects.filter(email__iexact=email, is_active=True)
    if tenant_id:
        qs = qs.filter(Q(id=tenant_id, parent__isnull=True) | Q(parent_id=tenant_id))

    users_to_update = list(qs)
    if not users_to_update:
        return Response({'error': 'Invalid request.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        validate_password(password, user=users_to_update[0])
    except DjangoValidationError as exc:
        return Response({'error': list(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)

    for u in users_to_update:
        u.set_password(password)
        u.save(update_fields=['password'])
    cache.delete(_forgot_otp_key(email))
    return Response({'message': 'Password has been reset.'})

@swagger_auto_schema(
    method='post',
    request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        required=['password'],
        properties={
            'password': openapi.Schema(type=openapi.TYPE_STRING, description='New password')
        }
    ),
    responses={200: openapi.Response(
        description="Password has been reset",
        examples={
            "application/json": {
                "message": "Password has been reset."
            }
        }
    ), 400: openapi.Response(
        description="Invalid or expired token",
        examples={
            "application/json": {
                "error": "Invalid or expired token."
            }
        }
    )}
)
@api_view(['POST'])
@permission_classes([AllowAny])
def password_reset_confirm_view(request, uidb64, token):
    password = request.data.get('password')
    if not password:
        return Response({'error': 'Password is required.'}, status=status.HTTP_400_BAD_REQUEST)
    User = get_user_model()
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)
        if default_token_generator.check_token(user, token):
            user.set_password(password)
            user.save()
            return Response({'message': 'Password has been reset.'})
        else:
            return Response({'error': 'Invalid or expired token.'}, status=status.HTTP_400_BAD_REQUEST)
    except (User.DoesNotExist, ValueError, TypeError):
        return Response({'error': 'Invalid request.'}, status=status.HTTP_400_BAD_REQUEST)

@api_view(['PATCH'])
@permission_classes([IsAuthenticated])
def change_password_view(request):
    """
    Endpoint for any authenticated user (including employees) to change their password.
    """
    user = request.user
    current_password = request.data.get('current_password')
    new_password = request.data.get('new_password')
    confirm_new_password = request.data.get('confirm_new_password')

    if not current_password or not new_password or not confirm_new_password:
        return Response(
            {'error': 'Current password, new password, and confirmation are required.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    if new_password != confirm_new_password:
        return Response(
            {'confirm_new_password': ['New passwords do not match.']},
            status=status.HTTP_400_BAD_REQUEST
        )

    if len(new_password) < 8:
        return Response(
            {'new_password': ['Password must be at least 8 characters long.']},
            status=status.HTTP_400_BAD_REQUEST
        )

    if not user.check_password(current_password):
        return Response(
            {'current_password': ['Current password is incorrect.']},
            status=status.HTTP_400_BAD_REQUEST
        )

    user.set_password(new_password)
    user.save(update_fields=['password'])
    return Response({'message': 'Password updated successfully.'}, status=status.HTTP_200_OK)

from rest_framework import viewsets
from .serializers import TeamMemberSerializer

class _IsRootTenantAdmin(BasePermission):
    message = "Only the root tenant admin can manage team members."

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        return bool(
            user
            and user.is_authenticated
            and getattr(user, 'role', None) == 'admin'
            and getattr(user, 'parent_id', None) is None
        )


class TeamViewSet(viewsets.ModelViewSet):
    """
    ViewSet for Admins to view, create, and modify their Team Managers.
    Enforces subscription limits: Free=0, Mid=2, Pro=5.
    """
    serializer_class = TeamMemberSerializer
    permission_classes = [IsAuthenticated, _IsRootTenantAdmin]
    
    def get_queryset(self):
        User = get_user_model()
        if getattr(self, 'swagger_fake_view', False): return User.objects.none()
        
        user = self.request.user
        tenant = user.active_tenant
        
        if user.role != 'admin' or user.parent_id is not None:
            return User.objects.none()
            
        return User.objects.filter(parent=tenant).exclude(id=tenant.id).order_by('-date_joined')

    def _enforce_team_limit(self, tenant, target_role, exclude_user_id=None):
        if target_role == 'admin':
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Cannot assign admin role to team members.")
        if target_role != 'employee':
            max_members = get_effective_limit(tenant, 'max_team_members', 0)
            qs = get_user_model().objects.filter(parent=tenant).exclude(id=tenant.id).exclude(role__iexact='employee').exclude(employee_profile__isnull=False)
            if exclude_user_id:
                qs = qs.exclude(id=exclude_user_id)
            current_members = qs.count()
            reason = get_limit_exceeded_reason(tenant, 'team')
            if reason:
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied(reason)
            if max_members >= 0 and current_members >= max_members:
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied(f"Your current plan limits you to {max_members} staff members. Upgrade for more.")
        
    def perform_create(self, serializer):
        tenant = self.request.user.active_tenant
        target_role = (serializer.validated_data.get('role') or 'employee').lower()
        self._enforce_team_limit(tenant, target_role)
        serializer.save()

    def perform_update(self, serializer):
        tenant = self.request.user.active_tenant
        instance = serializer.instance
        target_role = (serializer.validated_data.get('role') or instance.role or 'employee').lower()
        if target_role != (instance.role or '').lower():
            self._enforce_team_limit(tenant, target_role, exclude_user_id=instance.id)
        serializer.save()


@swagger_auto_schema(
    method='post',
    request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        required=['credential'],
        properties={
            'credential': openapi.Schema(type=openapi.TYPE_STRING, description='Google OAuth 2.0 credential (ID Token)')
        }
    ),
    responses={200: openapi.Response(
        description="Google Login Successful",
        examples={
            "application/json": {
                "success": True,
                "message": "Welcome back!",
                "token": "access_token",
                "refresh": "refresh_token",
                "user": {},
                "is_new_user": False,
                "profile_completed": True
            }
        }
    ), 400: openapi.Response(
        description="Invalid Token",
        examples={
            "application/json": {
                "success": False,
                "error": "Invalid or expired Google token"
            }
        }
    )}
)
@api_view(['POST'])
@permission_classes([AllowAny])
def google_login_view(request):
    """
    POST /api/users/google-login/
    Receives an ID Token (credential) from Google GIS, validates it, and logs the user in.
    Creates a new user account if they don't exist yet.
    """
    import requests
    from rest_framework_simplejwt.tokens import RefreshToken
    
    credential = request.data.get('credential')
    if not credential:
        return Response({'success': False, 'error': 'Credential token is required'}, status=status.HTTP_400_BAD_REQUEST)
        
    try:
        # Validate ID token using Google's tokeninfo API
        # This automatically validates expiration and signature
        response = requests.get(
            f'https://oauth2.googleapis.com/tokeninfo?id_token={credential}',
            timeout=10
        )
        if response.status_code != 200:
            return Response({'success': False, 'error': 'Invalid or expired Google token'}, status=status.HTTP_400_BAD_REQUEST)
            
        token_info = response.json()
        
        # Verify the client ID and email verification
        client_id = getattr(settings, 'GOOGLE_CLIENT_ID', None)
        if not client_id and not settings.DEBUG:
            return Response({'success': False, 'error': 'Google login is not configured.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        aud = token_info.get('aud')
        if client_id and aud != client_id:
            if not settings.DEBUG:
                return Response({'success': False, 'error': 'Token audience mismatch'}, status=status.HTTP_400_BAD_REQUEST)
        if token_info.get('email_verified') not in (True, 'true', 'True'):
            return Response({'success': False, 'error': 'Google email is not verified.'}, status=status.HTTP_400_BAD_REQUEST)
                
        email = _normalize_email(token_info.get('email'))
        if not email:
            return Response({'success': False, 'error': 'Email not provided by Google account'}, status=status.HTTP_400_BAD_REQUEST)
            
        User = get_user_model()
        user = User.objects.filter(email__iexact=email, parent__isnull=True).first()
        is_new_user = False
        
        if user:
            # Restrict Google Sign-in to business owners / parent admin accounts
            if user.parent is not None or user.role != 'admin':
                return Response({
                    'success': False,
                    'error': 'Google Sign-in is only available for business owner (admin) accounts. Please sign in with your email and password.'
                }, status=status.HTTP_403_FORBIDDEN)
                
            user.last_login_at = timezone.now()
            user.save(update_fields=['last_login_at'])
        else:
            # Register a new user with basic details from Google token info
            is_new_user = True
            first_name = token_info.get('given_name', '')
            last_name = token_info.get('family_name', '')
            
            # Since signup requires simple password, we generate a random secure one
            import secrets
            random_password = secrets.token_urlsafe(24)
            
            trial_end = timezone.now() + timedelta(days=14)
            
            with transaction.atomic():
                user = User.objects.create_user(
                    username=email,
                    email=email,
                    first_name=first_name,
                    last_name=last_name,
                    trial_ends_at=trial_end,
                    password=random_password,
                    last_login_at=timezone.now(),
                    role='admin',  # Google OAuth registers new users as business owner admin by default
                )
                from subscription.services import assign_trial_entitlements
                assign_trial_entitlements(user, str(request.data.get('selected_product') or 'erp'))

        from subscription.services import get_tenant_entitlements
        target_surface = str(request.data.get('target_surface') or '').strip().lower()
        entitlements = get_tenant_entitlements(user)
        if target_surface == 'crm' and not entitlements.get('has_crm'):
            return Response(
                {
                    'success': False,
                    'code': 'CRM_UPGRADE_REQUIRED',
                    'error': 'Your account only includes Cenvora ERP. Upgrade to ERP + CRM Bundle to access Cenvora CRM.',
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        if target_surface == 'erp' and not entitlements.get('has_erp'):
            return Response(
                {
                    'success': False,
                    'code': 'ERP_UPGRADE_REQUIRED',
                    'error': 'Your account only includes Cenvora CRM. Upgrade to ERP + CRM Bundle to access Cenvora ERP.',
                },
                status=status.HTTP_403_FORBIDDEN,
            )
            
        # Create audit log entry for the login
        from audit_log.models import AuditLog
        from audit_log.signals import get_client_ip
        AuditLog.objects.create(
            tenant=user.active_tenant,
            user=user,
            user_email=user.email,
            action='LOGIN',
            model_name='User',
            object_id=str(user.id),
            object_repr=str(user),
            ip_address=get_client_ip(request)
        )
        
        # Generate custom JWT tokens with role, email, username
        refresh = RefreshToken.for_user(user)
        refresh['username'] = user.username
        refresh['email'] = user.email
        refresh['role'] = user.role
        
        handoff_code = None
        if target_surface == 'crm' or (is_new_user and str(request.data.get('selected_product') or '').lower() == 'crm'):
            import secrets
            handoff_code = secrets.token_urlsafe(32)
            cache.set(f'auth:handoff:{handoff_code}', str(user.id), timeout=60)

        return Response({
            'success': True,
            'message': 'Welcome to Cenvora!' if not is_new_user else 'Account created successfully with Google!',
            'token': str(refresh.access_token),
            'refresh': str(refresh),
            'user': UserProfileSerializer(user).data,
            'entitlements': entitlements,
            'handoff_code': handoff_code,
            'is_new_user': is_new_user,
            'profile_completed': user.profile_completed
        }, status=status.HTTP_200_OK)
        
    except requests.RequestException:
        return Response({'success': False, 'error': 'Failed to communicate with Google authentication server'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    except Exception:
        return Response({'success': False, 'error': 'Google authentication failed.'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_handoff_view(request):
    """Issue a one-time cross-subdomain handoff code for an authenticated user."""
    import secrets
    from subscription.services import get_tenant_entitlements

    target_surface = str(request.data.get('target_surface') or 'crm').strip().lower()
    if target_surface not in ('crm', 'erp'):
        return Response({'error': 'Invalid target_surface. Must be "crm" or "erp".'}, status=status.HTTP_400_BAD_REQUEST)

    entitlements = get_tenant_entitlements(request.user)
    if target_surface == 'crm' and not entitlements.get('has_crm'):
        return Response(
            {
                'code': 'CRM_UPGRADE_REQUIRED',
                'error': 'Your account only includes Cenvora ERP. Upgrade to ERP + CRM Bundle to access Cenvora CRM.',
            },
            status=status.HTTP_403_FORBIDDEN,
        )
    if target_surface == 'erp' and not entitlements.get('has_erp'):
        return Response(
            {
                'code': 'ERP_UPGRADE_REQUIRED',
                'error': 'Your account only includes Cenvora CRM. Upgrade to ERP + CRM Bundle to access Cenvora ERP.',
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    handoff_code = secrets.token_urlsafe(32)
    cache.set(
        f'auth:handoff:{handoff_code}',
        {'user_id': str(request.user.id), 'target_surface': target_surface},
        timeout=60,
    )
    return Response(
        {
            'handoff_code': handoff_code,
            'target_surface': target_surface,
            'entitlements': entitlements,
        },
        status=status.HTTP_200_OK,
    )


@api_view(['POST'])
@permission_classes([AllowAny])
def exchange_handoff_view(request):
    """Exchange a one-time cross-subdomain handoff code for fresh JWT tokens."""
    from rest_framework_simplejwt.tokens import RefreshToken
    from subscription.services import get_tenant_entitlements

    code = str(request.data.get('code') or '').strip()
    if not code:
        return Response({'error': 'Handoff code is required.'}, status=status.HTTP_400_BAD_REQUEST)

    cache_key = f'auth:handoff:{code}'
    cached = cache.get(cache_key)
    if not cached:
        return Response({'error': 'Invalid or expired handoff code.'}, status=status.HTTP_400_BAD_REQUEST)
    cache.delete(cache_key)

    if isinstance(cached, dict):
        user_id = cached.get('user_id')
        cached_surface = str(cached.get('target_surface') or '').strip().lower()
    else:
        user_id = cached
        cached_surface = ''

    requested_surface = str(request.data.get('target_surface') or cached_surface or '').strip().lower()

    User = get_user_model()
    user = User.objects.filter(id=user_id, is_active=True).first()
    if not user:
        return Response({'error': 'User not found.'}, status=status.HTTP_404_NOT_FOUND)

    entitlements = get_tenant_entitlements(user)
    if requested_surface == 'crm' and not entitlements.get('has_crm'):
        return Response(
            {
                'code': 'CRM_UPGRADE_REQUIRED',
                'error': 'Your account only includes Cenvora ERP. Upgrade to ERP + CRM Bundle to access Cenvora CRM.',
            },
            status=status.HTTP_403_FORBIDDEN,
        )
    if requested_surface == 'erp' and not entitlements.get('has_erp'):
        return Response(
            {
                'code': 'ERP_UPGRADE_REQUIRED',
                'error': 'Your account only includes Cenvora CRM. Upgrade to ERP + CRM Bundle to access Cenvora ERP.',
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    refresh = RefreshToken.for_user(user)
    refresh['username'] = user.username
    refresh['email'] = user.email
    refresh['role'] = user.role
    return Response({
        'token': str(refresh.access_token),
        'refresh': str(refresh),
        'entitlements': entitlements,
        'target_surface': requested_surface or ('crm' if entitlements.get('has_crm') else 'erp'),
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
def logout_view(request):
    """Revoke refresh token on logout across ERP and CRM portals."""
    from rest_framework_simplejwt.tokens import RefreshToken

    refresh_token = str(request.data.get('refresh') or '').strip()
    if refresh_token:
        try:
            token_obj = RefreshToken(refresh_token)
            jti = token_obj.get('jti')
            if jti:
                cache.set(f'auth:revoked_jti:{jti}', 1, timeout=86400 * 7)
            if hasattr(token_obj, 'blacklist'):
                token_obj.blacklist()
        except Exception:
            pass

    if getattr(request, 'user', None) and request.user.is_authenticated:
        try:
            from audit_log.models import AuditLog
            from audit_log.signals import get_client_ip
            AuditLog.objects.create(
                tenant=getattr(request.user, 'active_tenant', None) or request.user,
                user=request.user,
                user_email=request.user.email,
                action='LOGOUT',
                model_name='User',
                object_id=str(request.user.id),
                object_repr=str(request.user),
                ip_address=get_client_ip(request),
            )
        except Exception:
            pass

    return Response({'success': True}, status=status.HTTP_200_OK)



