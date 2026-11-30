# Django
from sqlite3 import IntegrityError
from django.conf import settings
from django.contrib.auth import authenticate, login
from django.db import transaction
from django.db.models import Q, Sum, Prefetch
from django.http import HttpResponse
from django.shortcuts import render, get_object_or_404


from collections import Counter
from datetime import datetime, timezone

from django.http import HttpResponse, HttpResponseForbidden




from .models import WhatsAppNotification



# DRF
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated, IsAdminUser, IsAuthenticatedOrReadOnly
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
from allauth.socialaccount.providers.google.views import GoogleOAuth2Adapter
from allauth.socialaccount.providers.oauth2.client import OAuth2Client
from django.db.models import F
# Third party
import json
import razorpay
import requests as python_requests
import os

import hmac
import hashlib



# Local
from flowerapp import models, serializers
from .serializers import SignupSerializer, LoginSerializer,OrderSerializer
from .permissions import IsSuperAdmin
from .pagination import FlowerPagination, OrderPagination
from .paginator import AdminOrderPagination
from .tasks import send_order_confirmation_email,send_order_cancellation_email,send_status_update_email
from .tasks import send_whatsapp_order_notification


class FlowerListCreateAPIView(APIView):
    permission_classes = [AllowAny]
	
    def get(self, request):
        flowers = (
            models.Flower.objects.select_related("category").order_by("id")
        )
        category_id = request.GET.get("category")
        price_range=request.GET.get('price')
        if price_range:
            try:
                min_price,max_price=price_range.split("-")
                min_price = int(min_price)
                max_price=int(max_price)

                if max_price:
                    flowers=flowers.filter(price__gte=min_price,price__lte=max_price)
                else:
                    flowers=flowers.filter(price__gte=min_price)
            except ValueError:
                pass    

        if category_id:
            flowers = flowers.filter(category_id=category_id)
        paginator = FlowerPagination()
        result_page = paginator.paginate_queryset(flowers, request)
        serializer = serializers.FlowerSerializer(result_page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request):
            serializer = serializers.FlowerSerializer(data=request.data)
            if serializer.is_valid():
                serializer.save()
                return Response(serializer.data, status=status.HTTP_201_CREATED)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class FlowerDetailAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, pk):
        try:
            flower = models.Flower.objects.get(pk=pk)
            serializer = serializers.FlowerSerializer(flower, context={'request': request})
            return Response(serializer.data)
        except models.Flower.DoesNotExist:
            return Response({'error': 'Flower not found'}, status=404)

    def put(self, request, pk):
        try:
            flower = models.Flower.objects.get(pk=pk)
            serializer = serializers.FlowerSerializer(flower, data=request.data, context={'request': request})
            if serializer.is_valid():
                serializer.save()
                return Response(serializer.data)
            return Response(serializer.errors, status=400)
        except models.Flower.DoesNotExist:
            return Response({'error': 'Flower not found'}, status=404)

    def delete(self, request, pk):
        try:
            flower = models.Flower.objects.get(pk=pk)
            flower.delete()
            return Response({'message': 'Deleted successfully'}, status=204)
        except models.Flower.DoesNotExist:
            return Response({'error': 'Flower not found'}, status=404)

def flower_page(request):
    categories = models.Category.objects.all().order_by("name")
    return render(request, "flowers.html", {
        "categories": categories,
        "google_client_id": settings.GOOGLE_CLIENT_ID
    })

def flower_detail_page(request, pk):
    return render(request, 'flower_detail.html')

def login_page(request):
    return render(request, "signin.html", {
        'google_client_id': settings.GOOGLE_CLIENT_ID  # ✅ add this
    })

class MeView(APIView):
    permission_classes = [IsAuthenticated]  

    def get(self, request):
        user     = request.user
        customer = models.Customer.objects.filter(user=user).first()
        profile  = models.Profile.objects.filter(user=user).first() 
        return Response({
            'username':     user.username,
            'email':        user.email,
            'role':         profile.role,
            'phone_number': customer.phone_number if customer else '',
            'address':      customer.address      if customer else '',
            'city':         customer.city         if customer else '',
            'district':     customer.district     if customer else 'Alappuzha',
            'state':        customer.state        if customer else 'Kerala',
        })

import logging
logger = logging.getLogger(__name__)

class GoogleLoginAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        token = request.data.get('token')

        logger.info(f"Google login attempt, token prefix: {token[:20] if token else 'None'}")

        if not token:
            return Response({'error': 'Token required'}, status=400)

        try:
            # Verify ID token with Google
            google_response = python_requests.get(
                'https://oauth2.googleapis.com/tokeninfo',
                params={'id_token': token}
            )

            logger.info(f"Google response status: {google_response.status_code}")
            logger.info(f"Google response: {google_response.text}")

            idinfo = google_response.json()

            if 'error_description' in idinfo or 'error' in idinfo:
                logger.warning(f"Google token error: {idinfo}")
                return Response({'error': 'Invalid Google token'}, status=400)

            # Verify audience
            if idinfo.get('aud') != settings.GOOGLE_CLIENT_ID:
                logger.warning(f"AUD mismatch: {idinfo.get('aud')} != {settings.GOOGLE_CLIENT_ID}")
                return Response({'error': 'Token client mismatch'}, status=400)

            # Verify email is verified
            if idinfo.get('email_verified') not in [True, 'true']:
                return Response({'error': 'Email not verified by Google'}, status=400)

            # Extract user info
            email         = idinfo.get('email', '').lower().strip()
            name          = idinfo.get('name', '')
            first_name    = idinfo.get('given_name', '')
            last_name     = idinfo.get('family_name', '')
            base_username = email.split('@')[0]

            if not email:
                return Response({'error': 'Email not found in token'}, status=400)

            # Get or create user
            user, created = models.User.objects.get_or_create(
                email=email,
                defaults={
                    'username':   base_username,
                    'first_name': first_name,
                    'last_name':  last_name,
                }
            )

            if created:
                # Handle username collision
                if models.User.objects.filter(username=base_username).exclude(pk=user.pk).exists():
                    user.username = email.replace('@', '_').replace('.', '_')

                # No password — Google handles auth
                user.set_unusable_password()
                user.save()

                # ✅ Create Customer profile only for non-staff users
                if not user.is_superuser and not user.is_staff:
                    models.Customer.objects.get_or_create(user=user)
                    logger.info(f"Customer profile created for: {email}")

                logger.info(f"New user created via Google: {email}")

            else:
                # Update name on existing users
                user.first_name = first_name
                user.last_name  = last_name
                user.save(update_fields=['first_name', 'last_name'])

                # ✅ Create Customer if missing (safety net for existing users)
                if not user.is_superuser and not user.is_staff:
                    models.Customer.objects.get_or_create(user=user)

                logger.info(f"Existing user logged in via Google: {email}")

            # ✅ Determine role for frontend redirect
            if user.is_superuser or user.is_staff:
                role = 'superadmin'
            else:
                role = 'customer'

            logger.info(f"User role: {role} for {email}")

            # Generate JWT tokens
            refresh = RefreshToken.for_user(user)

            return Response({
                'access':      str(refresh.access_token),
                'refresh':     str(refresh),
                'email':       email,
                'name':        name,
                'username':    user.username,
                'is_new_user': created,
                'role':        role,  # ✅ frontend uses this to redirect
            }, status=200)

        except python_requests.exceptions.RequestException as e:
            logger.error(f"Network error verifying Google token: {e}")
            return Response({'error': 'Could not reach Google servers'}, status=503)

        except Exception as e:
            logger.error(f"Google login error: {e}", exc_info=True)
            return Response({'error': 'Google login failed'}, status=400)

class LoginAPIView(APIView):
    permission_classes = [AllowAny]
    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        username = serializer.validated_data['username']
        print("username", username)
        password = serializer.validated_data['password']
        user = authenticate(request, username=username, password=password)

        if user is not None:
            login(request, user)
            
            # ✅ generate fresh JWT tokens
            refresh = RefreshToken.for_user(user)
            
            return Response({
                "message": "Login successful",
                "access":  str(refresh.access_token),  # ✅
                "refresh": str(refresh),                # ✅
            }, status=status.HTTP_200_OK)
        else:
            return Response({"error": "Invalid credentials"}, status=status.HTTP_401_UNAUTHORIZED)

class LogoutAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get('refresh')

        if not refresh_token:
            return Response({'error': 'Refresh token required'}, status=400)

        try:
            token = RefreshToken(refresh_token)
            token.blacklist() 
            return Response({'message': 'Logged out successfully'})
        except Exception as e:
            return Response({'error': 'Invalid token'}, status=400)

def signup_page(request):
    return render(request, "signup.html", {
        'google_client_id': settings.GOOGLE_CLIENT_ID  # ✅ add this
    })


def _find_existing(customer, key):
    return models.Order.objects.filter(
        idempotency_key=key, customer=customer
    ).first()


def _order_response(order):
    return Response({
        'order_id':       order.id,
        'total':          order.total_amount,
        'status':         order.status,
        'payment_status': order.payment_status,
        'payment_method': order.payment_method,
    })


class BuyNowAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        customer, _ = models.Customer.objects.get_or_create(user=request.user)

        address         = (request.data.get('address') or '').strip()
        phone           = (request.data.get('phone') or '').strip()
        city            = request.data.get('city', '')
        pincode         = request.data.get('pincode', '')
        flower_ids      = request.data.get('flowers', [])
        payment_method  = request.data.get('payment_method', 'cod')
        idempotency_key = request.data.get('idempotency_key')

        if not idempotency_key:
            return Response({'error': 'Idempotency key required'}, status=400)

        # A retry of an existing order returns it before any other check
        existing = _find_existing(customer, idempotency_key)
        if existing:
            return _order_response(existing)

        if payment_method != 'cod':
            return Response({'error': 'Use create-payment API for online orders'}, status=400)

        if (not isinstance(flower_ids, list) or not flower_ids
                or not all(isinstance(i, int) for i in flower_ids)):
            return Response({'error': 'No flowers found'}, status=400)

        from .delivery_zones import is_delivery_allowed
        if not is_delivery_allowed(pincode or customer.pincode):
            return Response({
                'error': 'Sorry! We deliver only to Cherthala Taluk, Alappuzha area.'
            }, status=400)

        if not (address or customer.address) or not (phone or customer.phone_number):
            return Response({'error': 'Address and phone are required'}, status=400)

        flower_counts = Counter(flower_ids)

        try:
            with transaction.atomic():
                print("DEBUG 1: BUY NOW REQUEST STARTED", flush=True)
                logger.info("BUY NOW: Starting order creation")
                # 1. Lock every flower row in id order
                flowers = list(
                    models.Flower.objects.select_for_update()
                    .filter(id__in=flower_counts.keys())
                    .order_by('id')
                )

                # 2. Re-check for a duplicate now that we hold the locks
                existing = _find_existing(customer, idempotency_key)
                if existing:
                    return _order_response(existing)

                if len(flowers) != len(flower_counts):
                    raise ValidationError('Flower not found')

                # 3. Stock check and total, from the locked rows
                total = 0
                for f in flowers:
                    qty = flower_counts[f.id]
                    if f.stock < qty:
                        raise ValidationError(f'{f.name} is out of stock!')
                    total += f.price * qty

                # 4. Profile save, inside the transaction
                if address: customer.address      = address
                if phone:   customer.phone_number = phone
                if city:    customer.city         = city
                if pincode:
                    customer.pincode  = pincode
                    customer.district = 'Alappuzha'
                    customer.state    = 'Kerala'
                customer.save(update_fields=[
                    'address', 'phone_number', 'city',
                    'pincode', 'district', 'state'
                ])

                # 5. Order and items
                order = models.Order.objects.create(
                    customer=customer,
                    payment_method='cod',
                    status='confirmed',
                    payment_status='pending',
                    total_amount=total,
                    idempotency_key=idempotency_key,
                )
                print("DEBUG 4: ORDER CREATED", order.id, flush=True)
                models.OrderItem.objects.bulk_create([
                    models.OrderItem(
                        order=order, flower=f,
                        quantity=flower_counts[f.id], unit_price=f.price
                    ) for f in flowers
                ])
                print("DEBUG 5: ORDER ITEMS CREATED", flush=True)

                # 6. Deduct stock
                for f in flowers:
                    models.Flower.objects.filter(id=f.id).update(
                        stock=F('stock') - flower_counts[f.id]
                    )
                logger.info("BUY NOW: Order created: %s", order.id)
                print("DEBUG 6: STOCK UPDATED", flush=True)

                # 7. Remove only the ordered flowers from the cart
                models.CartItem.objects.filter(
                    cart__customer=customer,
                    flower_id__in=flower_counts.keys()
                ).delete()
                print("DEBUG 7: CART UPDATED", flush=True)

                # Runs only after a successful commit
                transaction.on_commit(lambda: send_order_confirmation_email.delay(order.id))
                print("DEBUG 8: EMAIL CALLBACK REGISTERED", flush=True)
                transaction.on_commit(
                    lambda: send_whatsapp_order_notification.delay(order.id)
                )
                print("DEBUG 9: WHATSAPP CALLBACK REGISTERED", flush=True)

        except IntegrityError:
            # Safety net: the unique constraint stopped a duplicate
            existing = _find_existing(customer, idempotency_key)
            if existing:
                return _order_response(existing)
            raise

        return _order_response(order)
class SignupAPIView(APIView):
    serializer_class = SignupSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        refresh = RefreshToken.for_user(user)

        return Response({
            "user": {
                "username": user.username,
                "email": user.email,
            },
            "refresh": str(refresh),
            "access": str(refresh.access_token)
        }, status=status.HTTP_201_CREATED)   


class OrderListAPIView(APIView):
    permission_classes = [IsSuperAdmin]

    def get(self, request):

        queryset = models.Order.objects.prefetch_related(
            Prefetch(
                'items',
                queryset=models.OrderItem.objects.select_related('flower')
            )
        ).select_related('customer','customer__user')

       

        # -------- Filters --------

        customer = request.query_params.get('customer')
        status = request.query_params.get('status')
        flower_name = request.query_params.get('flower_name')

        date_from = request.query_params.get('date_from')
        date_to = request.query_params.get('date_to')

        total_min = request.query_params.get('total_min')
        total_max = request.query_params.get('total_max')

        ordering = request.query_params.get('ordering', '-created_at')

        filters = Q()

        if customer:
            filters &= Q(customer__user__username__icontains=customer)

        if status:
            filters &= Q(status__iexact=status)

        if flower_name:
            filters &= Q(items__flower__name__icontains=flower_name)

        if date_from:
            filters &= Q(created_at__date__gte=date_from)

        if date_to:
            filters &= Q(created_at__date__lte=date_to)

        if total_min:
            filters &= Q(total_amount__gte=total_min)

        if total_max:
            filters &= Q(total_amount__lte=total_max)

        queryset = queryset.filter(filters).distinct()

        # Safe ordering whitelist
        allowed_ordering = [
            'created_at',
            '-created_at',
            'total_amount',
            '-total_amount'
        ]

        if ordering in allowed_ordering:
            queryset = queryset.order_by(ordering)

        # Pagination
        paginator = AdminOrderPagination()
        page = paginator.paginate_queryset(queryset, request)

        serializer = serializers.OrderSerializer(page, many=True)

        return paginator.get_paginated_response(serializer.data)

class OrderDetailAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        if request.user.is_staff or request.user.is_superuser:
            order = get_object_or_404(models.Order, pk=pk)
        else:
            order = get_object_or_404(models.Order, pk=pk, customer__user=request.user)

        serializer = serializers.OrderSerializer(order)
        return Response(serializer.data)

    def patch(self, request, pk):
        if request.user.is_staff or request.user.is_superuser:
            order = get_object_or_404(models.Order, pk=pk)
        else:
            order = get_object_or_404(models.Order, pk=pk, customer__user=request.user)

        new_status = request.data.get('status')

        allowed = [
            'payment_pending', 'payment_failed', 'confirmed',
            'processing', 'shipped', 'delivered', 'cancelled', 'refunded',
        ]
        if not new_status or new_status.lower() not in allowed:
            return Response({'error': f'Invalid status. Choose from {allowed}'}, status=400)

        order.status = new_status.lower()
        order.save(update_fields=['status'])
        if new_status.lower() in ('shipped', 'delivered'):
            send_status_update_email.delay(order.id, new_status.lower())
        return Response({'id': order.id, 'status': order.status})

        
def admin_orders_page(request):
    return render(request, 'admin_orders.html')

def admin_order_detail_page(request, pk):
    return render(request, 'order_detail.html')



class CartAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get_cart(self, request):
        customer = get_object_or_404(
            models.Customer,
            user=request.user
        )
        cart, _ = models.Cart.objects.get_or_create(
            customer=customer
        )
        return cart

    def get(self, request):
        customer = get_object_or_404(models.Customer, user=request.user)
        cart, _ = models.Cart.objects.get_or_create(customer=customer)
        
        cart = models.Cart.objects.prefetch_related(
            Prefetch('items', queryset=models.CartItem.objects.select_related('flower'))
        ).get(pk=cart.pk)
        
        serializer = serializers.CartSerializer(cart)
        return Response(serializer.data)

    def post(self, request):
        cart      = self.get_cart(request)
        flower_id = request.data.get('flower_id')
        quantity  = int(request.data.get('quantity', 1))

        if not flower_id:
            return Response(
                {'error': 'flower_id is required'},
                status=400
            )

        if quantity <= 0:
            return Response(
                {'error': 'quantity must be greater than 0'},
                status=400
            )

        # ✅ fresh stock fetch — not stale
        flower = get_object_or_404(
            models.Flower,
            pk=flower_id
        )

        existing_qty  = 0
        existing_item = None

        try:
            existing_item = models.CartItem.objects.get(
                cart=cart,
                flower=flower
            )
            existing_qty = existing_item.quantity
        except models.CartItem.DoesNotExist:
            pass

        total_qty = existing_qty + quantity

        # ✅ fresh stock check
        # re-fetch stock directly from DB
        # not from cached Python object
        current_stock = models.Flower.objects.filter(
            id=flower_id
        ).values_list('stock', flat=True).first()

        if current_stock < total_qty:
            return Response({
                'error': f'Only {current_stock} units available. '
                         f'You already have {existing_qty} in cart.'
            }, status=400)

        # add or increment
        if existing_item:
            existing_item.quantity = total_qty
            existing_item.save(update_fields=['quantity'])
            created = False
        else:
            models.CartItem.objects.create(
                cart=cart,
                flower=flower,
                quantity=quantity
            )
            created = True

        serializer = serializers.CartSerializer(cart)
        return Response(
            serializer.data,
            status=201 if created else 200
        )


class CartItemAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get_item(self, request, item_id):
        customer = get_object_or_404(models.Customer, user=request.user)
        cart     = get_object_or_404(models.Cart, customer=customer)
        return get_object_or_404(models.CartItem, pk=item_id, cart=cart)

    def patch(self, request, item_id):
        item     = self.get_item(request, item_id)
        quantity = request.data.get('quantity')

        if quantity is None:
            return Response({'error': 'quantity is required'}, status=400)

        quantity = int(quantity)
        if quantity <= 0:
            item.delete()
            return Response({'message': 'Item removed'}, status=200)

        if item.flower.stock < quantity:
            return Response(
                {'error': f'Only {item.flower.stock} units available'},
                status=400
            )

        item.quantity = quantity
        item.save(update_fields=['quantity'])
        return Response(serializers.CartItemSerializer(item).data)

    def delete(self, request, item_id):
        item = self.get_item(request, item_id)
        item.delete()
        return Response({'message': 'Item removed'}, status=200)



class CustomerOrderListAPIView(APIView):
    permission_classes = [IsAuthenticated]
    pagination_class = OrderPagination 

    def get(self, request):
        customer = get_object_or_404(models.Customer, user=request.user)

        orders = models.Order.objects.filter(
            customer=customer
        ).prefetch_related(
            Prefetch('items', queryset=models.OrderItem.objects.select_related('flower'))
        ).order_by('-created_at')

        serializer = serializers.OrderSerializer(orders, many=True,context={'request': request})
        return Response(serializer.data)

class CreatePaymentOrderAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user        = request.user
        customer, _ = models.Customer.objects.get_or_create(user=user)

        amount          = request.data.get('amount')
        flower_ids      = request.data.get('flowers', [])
        idempotency_key = request.data.get('idempotency_key')
        address         = request.data.get('address', '')
        phone           = request.data.get('phone', '')
        city            = request.data.get('city', '')
        pincode         = request.data.get('pincode', '')

        if not amount:
            return Response({'error': 'Amount required'}, status=400)
        if not flower_ids:
            return Response({'error': 'No flowers found'}, status=400)
        if not idempotency_key:
            return Response({'error': 'Idempotency key required'}, status=400)

        if address: customer.address      = address
        if phone:   customer.phone_number = phone
        if city:    customer.city         = city
        if pincode:
            customer.pincode  = pincode
            customer.district = 'Alappuzha'
            customer.state    = 'Kerala'
        customer.save()

        existing_order = models.Order.objects.filter(
            idempotency_key=idempotency_key,
            customer=customer
        ).first()
        if existing_order:
            return Response({
                'razorpay_order_id': existing_order.razorpay_order_id,
                'django_order_id':   existing_order.id,
                'amount':            int(float(existing_order.total_amount) * 100),
                'currency':          'INR',
                'key_id':            settings.RAZORPAY_KEY_ID,
                'payment_status':    existing_order.payment_status,
                'status':            existing_order.status,
            })

        flower_counts = Counter(flower_ids)
        flowers       = models.Flower.objects.filter(
            id__in=flower_counts.keys()
        )
        flower_map = {f.id: f for f in flowers}

        # ✅ validate BEFORE transaction
        for fl_id, qty in flower_counts.items():
            if fl_id not in flower_map:
                return Response(
                    {'error': 'Flower not found'},
                    status=400
                )
            if flower_map[fl_id].stock < qty:
                return Response({
                    'error': f'{flower_map[fl_id].name} '
                             f'only {flower_map[fl_id].stock} left'
                }, status=400)

        total = sum(
            flower_map[fl_id].price * qty
            for fl_id, qty in flower_counts.items()
        )

        client = razorpay.Client(
            auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)
        )
        payment_order = client.order.create({
            'amount':          int(float(total) * 100),
            'currency':        'INR',
            'payment_capture': 1
        })

        with transaction.atomic():
            order = models.Order.objects.create(
                customer=customer,
                payment_method='online',
                status='payment_pending',
                payment_status='pending',
                razorpay_order_id=payment_order['id'],
                total_amount=total,
                idempotency_key=idempotency_key,
            )

            items = []
            for fl_id, qty in flower_counts.items():
                flower = models.Flower.objects.select_for_update().get(id=fl_id)

                if flower.stock < qty:
                    raise ValidationError(f'{flower.name} is out of stock!')
                items.append(models.OrderItem(
                    order=order,
                    flower=flower,
                    quantity=qty,
                    unit_price=flower.price
                ))

            models.OrderItem.objects.bulk_create(items)

        return Response({
            'razorpay_order_id': payment_order['id'],
            'django_order_id':   order.id,
            'amount':            payment_order['amount'],
            'currency':          'INR',
            'key_id':            settings.RAZORPAY_KEY_ID,
        })

class RazorpayWebhookAPIView(APIView):
    authentication_classes = []
    permission_classes     = []

    def post(self, request):
        payload = request.body
        data    = json.loads(payload)
        event   = data.get('event')

        print("WEBHOOK EVENT:", event)

        if event == 'payment.captured':
            payment     = data['payload']['payment']['entity']
            rp_order_id = payment['order_id']

            try:
                with transaction.atomic():
                    # ✅ lock order row — prevent duplicate webhook processing
                    order = models.Order.objects.select_for_update().select_related(
                        'customer'
                    ).get(razorpay_order_id=rp_order_id)

                    # ✅ idempotency check — already processed? skip!
                    if order.payment_status == 'paid':
                        print("WEBHOOK ALREADY PROCESSED:", order.id)
                        return Response({'status': 'ok'})

                    order.status              = 'confirmed'
                    order.payment_status      = 'paid'
                    order.razorpay_payment_id = payment['id']

                    order.save(update_fields=[
                        'status',
                        'payment_status',
                        'razorpay_payment_id'
                    ])

                    # ✅ lock flower row + deduct stock atomically
                    for item in order.items.select_related('flower').all():
                        flower = models.Flower.objects.select_for_update().get(
                            id=item.flower.id
                        )

                        if flower.stock >= item.quantity:
                            flower.stock = F('stock') - item.quantity
                            flower.save()
                        else:
                            # stock ran out between order creation + payment
                            # still confirm order, just set stock to 0
                            flower.stock = 0
                            flower.save()

                    models.CartItem.objects.filter(
                        cart__customer=order.customer
                    ).delete()

                    print("ORDER CONFIRMED:", order.id)

                    transaction.on_commit(
                        lambda: send_order_confirmation_email.delay(order.id)
                    )

            except models.Order.DoesNotExist:
                return Response(
                    {'error': 'Order not found'},
                    status=404
                )

        elif event == 'payment.failed':
            payment     = data['payload']['payment']['entity']
            rp_order_id = payment['order_id']

            try:
                with transaction.atomic():
                    # ✅ lock order row here too
                    order = models.Order.objects.select_for_update().get(
                        razorpay_order_id=rp_order_id
                    )

                    # ✅ idempotency — already marked failed? skip!
                    if order.payment_status == 'failed':
                        print("WEBHOOK ALREADY PROCESSED:", order.id)
                        return Response({'status': 'ok'})

                    order.status         = 'payment_failed'
                    order.payment_status = 'failed'
                    order.save(update_fields=[
                        'status',
                        'payment_status'
                    ])
                    print("ORDER FAILED:", order.id)

            except models.Order.DoesNotExist:
                return Response(
                    {'error': 'Order not found'},
                    status=404
                )

        return Response({'status': 'ok'})

class OrderCancelAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, order_id):
        user     = request.user
        customer = get_object_or_404(models.Customer, user=user)

        # ✅ validate payment_id BEFORE transaction — no DB changes yet
        order = get_object_or_404(models.Order, id=order_id, customer=customer)
        if order.payment_method == 'online' and not order.razorpay_payment_id:
            return Response({'error': 'Payment ID not found, contact support'}, status=400)

        with transaction.atomic():
            # ✅ lock + fresh read inside transaction
            order = models.Order.objects.select_for_update().get(
                id=order_id,
                customer=customer
            )

            # ✅ status check INSIDE transaction after lock
            if order.status != 'confirmed':
                return Response({
                    'error': f'Order cannot be cancelled. Current status: {order.status}'
                }, status=400)

            # ✅ restore stock atomically
            for item in order.items.select_related('flower').all():
                models.Flower.objects.filter(
                    id=item.flower.id
                ).update(
                    stock=F('stock') + item.quantity
                )

            if order.payment_method == 'cod':
                order.status = 'cancelled'
                order.save(update_fields=['status'])

            elif order.payment_method == 'online':
                try:
                    client = razorpay.Client(
                        auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)
                    )
                    client.payment.refund(
                        order.razorpay_payment_id,
                        {'amount': int(float(order.total_amount) * 100)}
                    )
                    order.status         = 'cancelled'
                    order.payment_status = 'refunded'
                    order.save(update_fields=['status', 'payment_status'])

                except Exception:
                    raise ValidationError('Refund failed, please contact support')

            # ✅ on_commit INSIDE atomic block
            transaction.on_commit(
                lambda: send_order_cancellation_email.delay(order.id)
            )

        return Response({
            'message':        'Order cancelled successfully',
            'order_id':       order.id,
            'status':         order.status,
            'payment_status': order.payment_status,
            'payment_method': order.payment_method,
        })




class WhatsAppWebhookAPIView(APIView):

    authentication_classes = []
    permission_classes = []

    # -----------------------------------------
    # GET: Meta webhook verification
    # -----------------------------------------

    def get(self, request):

        mode = request.query_params.get("hub.mode")
        token = request.query_params.get("hub.verify_token")
        challenge = request.query_params.get("hub.challenge")

        verify_token = os.getenv("WHATSAPP_VERIFY_TOKEN")

        if (
            mode == "subscribe"
            and verify_token
            and token
            and hmac.compare_digest(token, verify_token)
            and challenge
        ):
            logger.info("WhatsApp webhook verified successfully")

            return HttpResponse(
                challenge,
                content_type="text/plain",
                status=200
            )

        logger.warning("WhatsApp webhook verification failed")

        return HttpResponseForbidden("Verification failed")

    # -----------------------------------------
    # POST: Receive WhatsApp status callbacks
    # -----------------------------------------

    def post(self, request):

        # 1. Get Meta App Secret
        app_secret = os.getenv("WHATSAPP_APP_SECRET")

        if not app_secret:
            logger.error("WhatsApp App Secret is not configured")

            return Response(
                {"error": "Webhook configuration error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        # 2. Get raw request body
        raw_body = request._request.body

        # 3. Get Meta signature
        signature = request.headers.get("X-Hub-Signature-256", "")

        # 4. Generate expected HMAC signature
        expected_signature = (
            "sha256=" +
            hmac.new(
                app_secret.encode("utf-8"),
                raw_body,
                hashlib.sha256
            ).hexdigest()
        )

        # 5. Verify signature
        if not signature or not hmac.compare_digest(
            signature,
            expected_signature
        ):
            logger.warning("Invalid WhatsApp webhook signature")

            return Response(
                {"error": "Invalid signature"},
                status=status.HTTP_403_FORBIDDEN
            )

        # 6. Parse webhook JSON
        try:
            payload = json.loads(raw_body)

        except (json.JSONDecodeError, UnicodeDecodeError):
            return Response(
                {"error": "Invalid JSON payload"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # 7. Extract entries
        entries = payload.get("entry", [])

        for entry in entries:

            changes = entry.get("changes", [])

            for change in changes:

                value = change.get("value", {})

                # Meta can send other webhook events too.
                # We only process message statuses here.
                statuses = value.get("statuses", [])

                for event in statuses:

                    message_id = event.get("id")
                    message_status = event.get("status")
                    timestamp = event.get("timestamp")

                    if not message_id or not message_status:
                        continue

                    # 8. Find and lock the notification
                    with transaction.atomic():

                        notification = (
                            WhatsAppNotification.objects
                            .select_for_update()
                            .filter(message_id=message_id)
                            .first()
                        )

                        if notification is None:
                            logger.warning(
                                "WhatsApp notification not found. "
                                "Message ID: %s",
                                message_id
                            )
                            continue

                        current_status = notification.status

                        # 9. Protect against duplicate and
                        # out-of-order webhook events

                        if current_status in (
                            WhatsAppNotification.Status.READ,
                            WhatsAppNotification.Status.FAILED
                        ):
                            continue

                        status_order = {
                            WhatsAppNotification.Status.PENDING: 0,
                            WhatsAppNotification.Status.ACCEPTED: 1,
                            WhatsAppNotification.Status.SENT: 2,
                            WhatsAppNotification.Status.DELIVERED: 3,
                            WhatsAppNotification.Status.READ: 4,
                        }

                        update_fields = []

                        # 10. Update status
                        if message_status == "failed":

                            # Do not downgrade an already delivered message
                            if current_status not in (
                                WhatsAppNotification.Status.DELIVERED,
                            ):
                                notification.status = (
                                    WhatsAppNotification.Status.FAILED
                                )
                                update_fields.append("status")

                                errors = event.get("errors", [])

                                if errors:
                                    error = errors[0]

                                    error_code = error.get("code")
                                    error_message = (
                                        error.get("error_data", {}).get("details")
                                        or error.get("message")
                                        or error.get("title")
                                    )

                                    notification.error_code = (
                                        str(error_code)
                                        if error_code is not None
                                        else None
                                    )

                                    notification.error_message = error_message

                                    update_fields.extend([
                                        "error_code",
                                        "error_message",
                                    ])

                        elif message_status in status_order:

                            incoming_order = status_order[message_status]
                            current_order = status_order.get(
                                current_status,
                                -1
                            )

                            if incoming_order > current_order:

                                notification.status = message_status
                                update_fields.append("status")

                        else:
                            continue

                        # 11. Save delivery/read timestamps
                        if timestamp:
                            try:
                                event_time = datetime.fromtimestamp(
                                    int(timestamp),
                                    tz=timezone.utc
                                )

                                if message_status == "delivered":
                                    notification.delivered_at = event_time
                                    update_fields.append("delivered_at")

                                elif message_status == "read":
                                    notification.read_at = event_time
                                    update_fields.append("read_at")

                                    # A read message was necessarily delivered
                                    if not notification.delivered_at:
                                        notification.delivered_at = event_time
                                        update_fields.append("delivered_at")

                            except (ValueError, TypeError, OverflowError):
                                logger.warning(
                                    "Invalid WhatsApp event timestamp: %s",
                                    timestamp
                                )

                        # 12. Update PostgreSQL
                        if update_fields:

                            update_fields.append("updated_at")

                            notification.save(
                                update_fields=update_fields
                            )

                            logger.info(
                                "WhatsApp notification updated. "
                                "Message ID: %s, Status: %s",
                                message_id,
                                notification.status
                            )

        # 13. Acknowledge successful webhook processing
        return Response(
            {"status": "received"},
            status=status.HTTP_200_OK
        )
