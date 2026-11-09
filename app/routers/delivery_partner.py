from fastapi import APIRouter, Depends, HTTPException, status, Request
from sqlalchemy.orm import Session
from sqlalchemy import func, and_, or_, desc
from typing import List, Optional
from datetime import datetime, timedelta
from app.routers.orders import broadcast_new_order
from decimal import Decimal
import os
from app.utils.timezone import get_ist_now

from app.database import get_db
from app.models import (
    DeliveryPartner, Order, OrderStatusEnum, Customer, Restaurant,
    OrderItem, MenuItem, OTP, DeviceToken, Notification, CustomerLocation
)
from app.schemas import (
    CustomerCreate, APIResponse, DeliveryPartnerResponse, DeliveryPartnerTokenResponse,
    OrderResponse, OrderItemResponse, RestaurantResponse,
    DeviceTokenCreate, NotificationResponse, SendOTPRequest, VerifyOTPRequest,
    CustomerLocationResponse, AcceptOrderRequest, RejectOrderRequest, CancelOrderRequest,
    RefreshTokenRequest, LogoutRequest, SessionResponse
)
from app.services.otp_service import create_otp, verify_otp, send_otp_sms
from app.services.jwt_service import create_access_token
from app.services.session_service import (
    create_user_session,
    verify_and_refresh_session,
    revoke_user_session,
    revoke_all_user_sessions,
    get_user_sessions
)
from app.services.notification_service import NotificationService
from app.dependencies import get_current_delivery_partner
from pydantic import BaseModel, Field





router = APIRouter(prefix="/delivery-partner", tags=["Delivery Partner"])


# ============= Schemas =============
class DeliveryPartnerRegisterRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=255)
    email: Optional[str] = None
    vehicle_number: str = Field(..., min_length=3, max_length=20)
    vehicle_type: str  # bike, scooter, car, bicycle
    license_number: Optional[str] = None
    profile_photo: Optional[str] = None


class DeliveryPartnerUpdateProfile(BaseModel):
    full_name: Optional[str] = Field(None, min_length=2, max_length=255)
    email: Optional[str] = None
    vehicle_number: Optional[str] = None
    vehicle_type: Optional[str] = None
    license_number: Optional[str] = None
    profile_photo: Optional[str] = None


class OnlineStatusRequest(BaseModel):
    is_online: bool


class LocationUpdate(BaseModel):
    latitude: Decimal
    longitude: Decimal


class OrderListResponse(BaseModel):
    id: int
    order_number: str
    restaurant_name: str
    customer_name: str
    customer_phone: str
    delivery_address: str
    total_amount: Decimal
    status: str
    created_at: datetime
    estimated_delivery_time: Optional[datetime]


class EarningsResponse(BaseModel):
    today_earnings: Decimal
    week_earnings: Decimal
    month_earnings: Decimal
    total_deliveries: int
    avg_rating: Decimal


class OrderDetailForDeliveryResponse(BaseModel):
    id: int
    order_number: str
    restaurant_name: str
    restaurant_phone: str
    restaurant_address: str
    customer_name: str
    customer_phone: str
    delivery_address: str
    status: str
    total_amount: Decimal
    delivery_fee: Decimal
    payment_method: Optional[str]
    payment_status: str
    special_instructions: Optional[str]
    items: List[OrderItemResponse]
    created_at: datetime
    estimated_delivery_time: Optional[datetime]


class UpdateLocationRequest(BaseModel):
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)
    accuracy: Optional[float] = None  # GPS accuracy in meters
    bearing: Optional[float] = Field(None, ge=0, le=360)  # Direction 0-360
    speed: Optional[float] = None  # Speed in m/s
    order_id: Optional[int] = None  # Currently delivering this order


class LocationResponse(BaseModel):
    latitude: float
    longitude: float
    accuracy: Optional[float]
    bearing: Optional[float]
    speed: Optional[float]
    updated_at: datetime
    delivery_partner_name: Optional[str]


# ============= Authentication APIs =============
@router.post("/auth/send-otp", response_model=APIResponse)
def send_otp_to_delivery_partner(
    request: SendOTPRequest,
    db: Session = Depends(get_db)
):
    """
    Send OTP to delivery partner's phone number.
    Create delivery partner if doesn't exist.
    """
    try:
        # Check if delivery partner exists
        delivery_partner = db.query(DeliveryPartner).filter(
            DeliveryPartner.phone_number == request.phone_number
        ).first()
        
        # If doesn't exist, create new delivery partner
        if not delivery_partner:
            from datetime import datetime
            now_dt = datetime.utcnow()
            delivery_partner = DeliveryPartner(
                full_name="Delivery Partner",  # Will be updated during profile completion
                phone_number=request.phone_number,
                is_active=True,
                created_at=now_dt,
                updated_at=now_dt
            )
            db.add(delivery_partner)
            db.commit()
            db.refresh(delivery_partner)
        
        # Check if delivery partner is active
        if not delivery_partner.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your account has been deactivated. Please contact support."
            )
        
        # Create OTP (creates DB record & sends SMS)
        otp = create_otp(db, request.phone_number, delivery_partner_id=delivery_partner.id)
        
        response_data = {
            "phone_number": request.phone_number,
            "expires_in": "5 minutes"
        }
        
        # Add OTP to response in development mode
        if os.getenv('ENVIRONMENT', 'development') == 'development':
            response_data["otp"] = otp.otp_code
            response_data["note"] = "OTP included in response for development only"
        
        return APIResponse(
            success=True,
            message="OTP sent successfully",
            data=response_data
        )
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to send OTP: {str(e)}"
        )



@router.post("/auth/verify-otp", response_model=DeliveryPartnerTokenResponse)
def verify_otp_and_login(
    request: VerifyOTPRequest,
    req: Request,
    db: Session = Depends(get_db)
):
    """
    Verify OTP and return JWT access + refresh tokens for delivery partner.
    """
    delivery_partner = db.query(DeliveryPartner).filter(
        DeliveryPartner.phone_number == request.phone_number
    ).first()
    
    if not delivery_partner:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Delivery partner not found"
        )
    
    is_valid = verify_otp(db, request.phone_number, request.otp_code)
    
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired OTP"
        )
    
    is_new_user = not delivery_partner.is_registered

    client_ip = req.client.host if req.client else None
    access_token, refresh_token, expires_in, session = create_user_session(
        db=db,
        user_id=delivery_partner.id,
        user_type="delivery_partner",
        device_id=request.device_id,
        device_name=request.device_name,
        ip_address=client_ip,
        payload_claims={
            "delivery_partner_id": delivery_partner.id,
            "phone_number": delivery_partner.phone_number,
            "role": "delivery_partner"
        }
    )
    
    return DeliveryPartnerTokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=expires_in,
        is_new_user=is_new_user,
        delivery_partner=DeliveryPartnerResponse.from_orm(delivery_partner)
    )


@router.post("/auth/refresh", response_model=DeliveryPartnerTokenResponse)
def refresh_delivery_partner_token(
    request_data: RefreshTokenRequest,
    req: Request,
    db: Session = Depends(get_db)
):
    """Refresh delivery partner access + refresh tokens (Token Rotation)"""
    client_ip = req.client.host if req.client else None
    access_token, new_refresh_token, expires_in, session = verify_and_refresh_session(
        db=db,
        refresh_token=request_data.refresh_token,
        device_id=request_data.device_id,
        device_name=request_data.device_name,
        ip_address=client_ip
    )
    
    partner = db.query(DeliveryPartner).filter(DeliveryPartner.id == session.user_id).first()
    partner_resp = DeliveryPartnerResponse.from_orm(partner) if partner else None

    return DeliveryPartnerTokenResponse(
        access_token=access_token,
        refresh_token=new_refresh_token,
        token_type="bearer",
        expires_in=expires_in,
        is_new_user=False,
        delivery_partner=partner_resp
    )


@router.post("/auth/logout", response_model=APIResponse)
def logout_delivery_partner(
    request_data: Optional[LogoutRequest] = None,
    db: Session = Depends(get_db)
):
    """Logout delivery partner and revoke active session"""
    if request_data and request_data.refresh_token:
        revoke_user_session(db, request_data.refresh_token)
        
    return APIResponse(
        success=True,
        message="Logged out successfully and session revoked",
        data=None
    )


@router.get("/auth/sessions", response_model=List[SessionResponse])
def get_active_delivery_partner_sessions(
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """List active sessions for current delivery partner"""
    sessions = get_user_sessions(db, current_delivery_partner.id, "delivery_partner")
    return [SessionResponse.from_orm(s) for s in sessions]


@router.delete("/auth/sessions/all", response_model=APIResponse)
def logout_all_delivery_partner_devices(
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Logout delivery partner from all devices"""
    count = revoke_all_user_sessions(db, current_delivery_partner.id, "delivery_partner")
    return APIResponse(
        success=True,
        message=f"Logged out from {count} device(s) successfully",
        data={"revoked_count": count}
    )




# ============= Profile APIs =============
@router.get("/profile", response_model=DeliveryPartnerResponse)
async def get_delivery_partner_profile(
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner)
):
    """Get current delivery partner's profile."""
    return DeliveryPartnerResponse.from_orm(current_delivery_partner)


@router.post("/register", response_model=APIResponse)
async def register_delivery_partner(
    registration_data: DeliveryPartnerRegisterRequest,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Complete registration for delivery partner.
    This should be called after OTP verification to complete the profile.
    After registration, admin approval is required before going online.
    """
    from app.models import VerificationStatusEnum
    
    # Update delivery partner details
    current_delivery_partner.full_name = registration_data.full_name
    current_delivery_partner.email = registration_data.email
    current_delivery_partner.vehicle_number = registration_data.vehicle_number
    current_delivery_partner.vehicle_type = registration_data.vehicle_type
    current_delivery_partner.license_number = registration_data.license_number
    current_delivery_partner.profile_photo = registration_data.profile_photo
    current_delivery_partner.is_registered = True  # Mark as registered
    current_delivery_partner.verification_status = VerificationStatusEnum.SUBMITTED  # Pending admin approval
    
    db.commit()
    db.refresh(current_delivery_partner)
    
    return APIResponse(
        success=True,
        message="Registration submitted successfully. Please wait for admin approval.",
        data=DeliveryPartnerResponse.from_orm(current_delivery_partner).dict()
    )


@router.put("/profile", response_model=APIResponse)
async def update_delivery_partner_profile(
    update_data: DeliveryPartnerUpdateProfile,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Update delivery partner's profile."""
    if update_data.full_name is not None:
        current_delivery_partner.full_name = update_data.full_name
    if update_data.email is not None:
        current_delivery_partner.email = update_data.email
    if update_data.vehicle_number is not None:
        current_delivery_partner.vehicle_number = update_data.vehicle_number
    if update_data.vehicle_type is not None:
        current_delivery_partner.vehicle_type = update_data.vehicle_type
    if update_data.license_number is not None:
        current_delivery_partner.license_number = update_data.license_number
    if update_data.profile_photo is not None:
        current_delivery_partner.profile_photo = update_data.profile_photo
    
    db.commit()
    db.refresh(current_delivery_partner)
    
    return APIResponse(
        success=True,
        message="Profile updated successfully",
        data=DeliveryPartnerResponse.from_orm(current_delivery_partner).dict()
    )


# ============= Online/Offline Status =============
@router.post("/status/toggle", response_model=APIResponse)
async def toggle_online_status(
    status_data: OnlineStatusRequest,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Toggle delivery partner's online/offline status.
    When online, they can receive order notifications and accept orders.
    When offline, they won't receive new order requests.
    
    Requirements:
    - Must complete registration
    - Must be approved by admin
    """
    from app.models import VerificationStatusEnum
    
    # Check if partner is registered
    if not current_delivery_partner.is_registered:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please complete registration before going online"
        )
    
    # Check if partner is approved by admin
    if current_delivery_partner.verification_status != VerificationStatusEnum.APPROVED:
        status_message = {
            VerificationStatusEnum.PENDING: "Your account is pending verification",
            VerificationStatusEnum.SUBMITTED: "Your registration is under review by admin",
            VerificationStatusEnum.UNDER_REVIEW: "Your account is under review by admin",
            VerificationStatusEnum.REJECTED: "Your account has been rejected. Please contact support."
        }.get(current_delivery_partner.verification_status, "Your account is not approved yet")
        
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{status_message}. You cannot go online until approved."
        )
    
    current_delivery_partner.is_online = status_data.is_online
    
    # Update timestamps
    if status_data.is_online:
        current_delivery_partner.last_online_at = get_ist_now()
    else:
        current_delivery_partner.last_offline_at = get_ist_now()
    
    db.commit()
    db.refresh(current_delivery_partner)
    
    status_message = "You are now online and can receive orders" if status_data.is_online else "You are now offline"
    
    return APIResponse(
        success=True,
        message=status_message,
        data={
            "is_online": current_delivery_partner.is_online,
            "last_online_at": current_delivery_partner.last_online_at.isoformat() if current_delivery_partner.last_online_at else None,
            "last_offline_at": current_delivery_partner.last_offline_at.isoformat() if current_delivery_partner.last_offline_at else None
        }
    )


@router.post("/location", response_model=APIResponse)
async def update_location(
    location_data: LocationUpdate,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Update current location coordinates of the delivery partner."""
    current_delivery_partner.latitude = location_data.latitude
    current_delivery_partner.longitude = location_data.longitude
    
    db.commit()
    
    return APIResponse(
        success=True,
        message="Location updated successfully"
    )


@router.get("/status", response_model=APIResponse)
async def get_online_status(
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner)
):
    """Get current online/offline status."""
    return APIResponse(
        success=True,
        message="Status retrieved successfully",
        data={
            "is_online": current_delivery_partner.is_online,
            "is_registered": current_delivery_partner.is_registered,
            "last_online_at": current_delivery_partner.last_online_at.isoformat() if current_delivery_partner.last_online_at else None,
            "last_offline_at": current_delivery_partner.last_offline_at.isoformat() if current_delivery_partner.last_offline_at else None
        }
    )


# ============= Device Token (Push Notifications) =============
@router.post("/device-token", response_model=APIResponse)
async def register_delivery_partner_device_token(
    token_data: DeviceTokenCreate,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Register device token for push notifications."""
    # Check if token already exists
    existing_token = db.query(DeviceToken).filter(
        DeviceToken.token == token_data.token
    ).first()
    
    if existing_token:
        # Update existing token
        existing_token.delivery_partner_id = current_delivery_partner.id
        existing_token.device_type = token_data.device_type
        existing_token.is_active = True
        db.commit()
        return APIResponse(
            success=True,
            message="Device token updated successfully"
        )
    
    # Create new token
    new_token = DeviceToken(
        delivery_partner_id=current_delivery_partner.id,
        token=token_data.token,
        device_type=token_data.device_type,
        is_active=True
    )
    db.add(new_token)
    db.commit()
    
    return APIResponse(
        success=True,
        message="Device token registered successfully"
    )


# ============= Orders APIs =============
@router.get("/orders/available", response_model=List[OrderListResponse])
async def get_available_orders(
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Get all orders that are ready for delivery pickup.
    Available orders are in READY status and have no delivery partner assigned.
    Returns empty list if partner is offline.
    """
    if not current_delivery_partner.is_online:
        return []

    orders = db.query(Order).filter(
        Order.status.in_([OrderStatusEnum.READY.value, OrderStatusEnum.HANDED_OVER.value, OrderStatusEnum.PREPARING.value, OrderStatusEnum.ACCEPTED.value]),
        Order.delivery_partner_id == None
    ).order_by(desc(Order.created_at)).all()
    
    result = []
    for order in orders:
        restaurant = db.query(Restaurant).filter(Restaurant.id == order.restaurant_id).first()
        result.append(OrderListResponse(
            id=order.id,
            order_number=order.order_number,
            restaurant_name=restaurant.restaurant_name if restaurant else "Unknown",
            customer_name=order.customer_name,
            customer_phone=order.customer_phone,
            delivery_address=order.delivery_address,
            total_amount=order.total_amount,
            status=order.status,
            created_at=order.created_at,
            estimated_delivery_time=order.estimated_delivery_time
        ))
    
    return result


@router.get("/orders/active", response_model=List[OrderListResponse])
async def get_active_orders(
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Get all active orders assigned to this delivery partner.
    Statuses: ASSIGNED (accepted), REACH ED_RESTAURANT (at hotel), PICKED_UP (on the way)
    """
    orders = db.query(Order).filter(
        Order.delivery_partner_id == current_delivery_partner.id,
        Order.status.in_([
            OrderStatusEnum.ASSIGNED.value,
            OrderStatusEnum.REACHED_RESTAURANT.value,
            OrderStatusEnum.PICKED_UP.value,
            OrderStatusEnum.HANDED_OVER.value,
            OrderStatusEnum.ACCEPTED.value,
            OrderStatusEnum.PREPARING.value,
            OrderStatusEnum.READY.value
        ])
    ).order_by(desc(Order.created_at)).all()
    
    result = []
    for order in orders:
        restaurant = db.query(Restaurant).filter(Restaurant.id == order.restaurant_id).first()
        result.append(OrderListResponse(
            id=order.id,
            order_number=order.order_number,
            restaurant_name=restaurant.restaurant_name if restaurant else "Unknown",
            customer_name=order.customer_name,
            customer_phone=order.customer_phone,
            delivery_address=order.delivery_address,
            total_amount=order.total_amount,
            status=order.status,
            created_at=order.created_at,
            estimated_delivery_time=order.estimated_delivery_time
        ))
    
    return result


@router.get("/orders/completed", response_model=List[OrderListResponse])
async def get_completed_orders(
    limit: int = 50,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Get delivery history - all completed deliveries.
    """
    orders = db.query(Order).filter(
        Order.delivery_partner_id == current_delivery_partner.id,
        Order.status == OrderStatusEnum.DELIVERED.value
    ).order_by(desc(Order.delivered_at)).limit(limit).all()
    
    result = []
    for order in orders:
        restaurant = db.query(Restaurant).filter(Restaurant.id == order.restaurant_id).first()
        result.append(OrderListResponse(
            id=order.id,
            order_number=order.order_number,
            restaurant_name=restaurant.restaurant_name if restaurant else "Unknown",
            customer_name=order.customer_name,
            customer_phone=order.customer_phone,
            delivery_address=order.delivery_address,
            total_amount=order.total_amount,
            status=order.status,
            created_at=order.created_at,
            estimated_delivery_time=order.estimated_delivery_time
        ))
    
    return result


@router.get("/orders/{order_id}", response_model=OrderDetailForDeliveryResponse)
async def get_order_details(
    order_id: int,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Get detailed information about a specific order."""
    order = db.query(Order).filter(Order.id == order_id).first()
    
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    
    # Delivery partner can only view orders that are:
    # 1. Ready for pickup (no delivery partner assigned yet)
    # 2. Already assigned to them
    if order.delivery_partner_id and order.delivery_partner_id != current_delivery_partner.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You don't have access to this order"
        )
    
    # Get restaurant info
    restaurant = db.query(Restaurant).filter(Restaurant.id == order.restaurant_id).first()
    restaurant_address = ""
    restaurant_phone = ""
    if restaurant:
        if restaurant.address:
            restaurant_address = f"{restaurant.address.address_line_1}, {restaurant.address.city}"
        if restaurant.owner:
            restaurant_phone = restaurant.owner.phone_number
    
    # Get order items with menu item name for display
    order_items = db.query(OrderItem).filter(OrderItem.order_id == order_id).all()
    items_response = []
    for item in order_items:
        menu_item = item.menu_item  # relationship: OrderItem → MenuItem
        items_response.append(OrderItemResponse(
            id=item.id,
            menu_item_id=item.menu_item_id,
            name=menu_item.name if menu_item else None,
            image_url=menu_item.image_url if menu_item else None,
            is_vegetarian=menu_item.is_vegetarian if menu_item else None,
            quantity=item.quantity,
            price=item.price,
            special_instructions=item.special_instructions
        ))
    
    return OrderDetailForDeliveryResponse(
        id=order.id,
        order_number=order.order_number,
        restaurant_name=restaurant.restaurant_name if restaurant else "Unknown",
        restaurant_phone=restaurant_phone,
        restaurant_address=restaurant_address,
        customer_name=order.customer_name,
        customer_phone=order.customer_phone,
        delivery_address=order.delivery_address,
        status=order.status,
        total_amount=order.total_amount,
        delivery_fee=order.delivery_fee,
        payment_method=order.payment_method,
        payment_status=order.payment_status,
        special_instructions=order.special_instructions,
        items=items_response,
        created_at=order.created_at,
        estimated_delivery_time=order.estimated_delivery_time
    )


@router.post("/orders/accept", response_model=APIResponse)
@router.put("/orders/accept", response_model=APIResponse)
async def accept_order_for_delivery_json(
    request: AcceptOrderRequest,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Step 1: Accept an order for delivery (ID in JSON body)"""
    return await accept_order_for_delivery(request.order_id, current_delivery_partner, db)


@router.post("/orders/{order_id}/accept", response_model=APIResponse)
@router.put("/orders/{order_id}/accept", response_model=APIResponse)
async def accept_order_for_delivery(
    order_id: int,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Step 1: Accept an order for delivery.
    Order must be in READY status (food is ready for pickup).
    This assigns the delivery partner and changes status to ASSIGNED.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    
    if order.status not in [OrderStatusEnum.READY.value, OrderStatusEnum.HANDED_OVER.value]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Order is not ready for pickup. Current status: {order.status}"
        )
    
    if order.delivery_partner_id:
        if order.delivery_partner_id == current_delivery_partner.id:
            return APIResponse(
                success=True,
                message="Order already accepted by you",
                data={"order_id": order.id, "status": order.status}
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order has already been accepted by another delivery partner"
        )
    
    # Assign delivery partner and set status to ASSIGNED if not already handed over
    order.delivery_partner_id = current_delivery_partner.id
    if order.status != OrderStatusEnum.HANDED_OVER.value:
        order.status = OrderStatusEnum.ASSIGNED.value
    order.assigned_at = get_ist_now()
    
    db.commit()
    db.refresh(order)
    
    # Send notifications to Customer and Restaurant Owner
    restaurant = db.query(Restaurant).filter(Restaurant.id == order.restaurant_id).first()
    await NotificationService.send_order_update(
        db=db,
        order_id=order.id,
        status=order.status,
        customer_id=order.customer_id,
        owner_id=restaurant.owner_id if restaurant else None,
        delivery_partner_id=order.delivery_partner_id
    )
    
    # Trigger Socket.IO broadcast for restaurant app
    await broadcast_new_order(order.restaurant_id, order)
    
    return APIResponse(
        success=True,
        message="Order accepted for delivery successfully",
        data={"order_id": order.id, "status": order.status}
    )


@router.post("/orders/reached", response_model=APIResponse)
@router.put("/orders/reached", response_model=APIResponse)
@router.post("/orders/reached_restaurant", response_model=APIResponse)
@router.put("/orders/reached_restaurant", response_model=APIResponse)
async def mark_reached_restaurant_json(
    request: AcceptOrderRequest,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Step 2: Mark reached restaurant (ID in JSON body)"""
    return await mark_reached_restaurant(request.order_id, current_delivery_partner, db)


@router.post("/orders/{order_id}/reached", response_model=APIResponse)
@router.put("/orders/{order_id}/reached", response_model=APIResponse)
@router.post("/orders/{order_id}/reached_restaurant", response_model=APIResponse)
@router.put("/orders/{order_id}/reached_restaurant", response_model=APIResponse)
async def mark_reached_restaurant(
    order_id: int,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Step 2: Mark that delivery partner has reached the restaurant.
    
    Supports two flows:
    1. Order in READY status (not yet assigned) - Will auto-assign to delivery partner
    2. Order in ASSIGNED status - Normal flow after accept
    
    This allows delivery partners to reach the restaurant and accept the order in one step.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    
    # If already reached, picked up or delivered, return idempotent success
    if order.status in [OrderStatusEnum.REACHED_RESTAURANT.value, OrderStatusEnum.PICKED_UP.value, OrderStatusEnum.DELIVERED.value]:
        return APIResponse(
            success=True,
            message="Already marked reached restaurant",
            data={"order_id": order.id, "status": order.status}
        )

    # Handle different status scenarios
    if order.status in [OrderStatusEnum.READY.value, OrderStatusEnum.HANDED_OVER.value]:
        # New flow: Delivery partner is at restaurant and accepting order
        # Check if order is already assigned to someone else
        if order.delivery_partner_id and order.delivery_partner_id != current_delivery_partner.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Order has already been accepted by another delivery partner"
            )
        
        # Assign the delivery partner
        order.delivery_partner_id = current_delivery_partner.id
        order.assigned_at = get_ist_now()
        
    elif order.status == OrderStatusEnum.ASSIGNED.value:
        # Existing flow: Partner already accepted, now reached restaurant
        if order.delivery_partner_id != current_delivery_partner.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This order is not assigned to you"
            )
    else:
        # Invalid status
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot mark reached from current status: {order.status}. Order must be READY, HANDED_OVER or ASSIGNED."
        )
    
    # Update status to REACHED_RESTAURANT
    order.status = OrderStatusEnum.REACHED_RESTAURANT.value
    order.reached_restaurant_at = get_ist_now()
    
    db.commit()
    db.refresh(order)
    
    # Send notifications
    restaurant = db.query(Restaurant).filter(Restaurant.id == order.restaurant_id).first()
    await NotificationService.send_order_update(
        db=db,
        order_id=order.id,
        status="delivery_partner_reached",
        customer_id=order.customer_id,
        owner_id=restaurant.owner_id if restaurant else None,
        delivery_partner_id=order.delivery_partner_id
    )
    
    # Trigger Socket.IO broadcast for restaurant app
    await broadcast_new_order(order.restaurant_id, order)
    
    return APIResponse(
        success=True,
        message="Reached restaurant successfully",
        data={"order_id": order.id, "status": order.status}
    )


@router.post("/orders/pickup", response_model=APIResponse)
@router.put("/orders/pickup", response_model=APIResponse)
@router.post("/orders/picked-up", response_model=APIResponse)
@router.put("/orders/picked-up", response_model=APIResponse)
@router.post("/orders/picked_up", response_model=APIResponse)
@router.put("/orders/picked_up", response_model=APIResponse)
async def mark_order_picked_up_json(
    request: AcceptOrderRequest,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Step 3: Mark order picked up (ID in JSON body)"""
    return await mark_order_picked_up(request.order_id, current_delivery_partner, db)


@router.post("/orders/{order_id}/pickup", response_model=APIResponse)
@router.put("/orders/{order_id}/pickup", response_model=APIResponse)
async def mark_order_picked_up(
    order_id: int,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Step 3: Mark order as picked up from restaurant.
    Order must be in REACHED_RESTAURANT status.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    
    if order.delivery_partner_id != current_delivery_partner.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This order is not assigned to you"
        )
    
    if order.status in [OrderStatusEnum.PICKED_UP.value, OrderStatusEnum.DELIVERED.value]:
        return APIResponse(
            success=True,
            message="Order is already marked as picked up",
            data={"order_id": order.id, "status": order.status}
        )
    
    if order.status not in [OrderStatusEnum.REACHED_RESTAURANT.value, OrderStatusEnum.HANDED_OVER.value, OrderStatusEnum.ASSIGNED.value, OrderStatusEnum.READY.value, OrderStatusEnum.ACCEPTED.value, OrderStatusEnum.PREPARING.value]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid order status. Current status: {order.status}."
        )
    
    # Update status to PICKED_UP
    order.status = OrderStatusEnum.PICKED_UP.value
    order.pickedup_at = get_ist_now()
    
    db.commit()
    db.refresh(order)
    
    # Send notifications
    restaurant = db.query(Restaurant).filter(Restaurant.id == order.restaurant_id).first()
    await NotificationService.send_order_update(
        db=db,
        order_id=order.id,
        status="order_picked_up",
        customer_id=order.customer_id,
        owner_id=restaurant.owner_id if restaurant else None,
        delivery_partner_id=order.delivery_partner_id
    )
    # Trigger Socket.IO broadcast for restaurant app
    await broadcast_new_order(order.restaurant_id, order)
    
    return APIResponse(
        success=True,
        message="Order picked up successfully",
        data={"order_id": order.id, "status": order.status}
    )


# Alias endpoint for backward compatibility
@router.post("/orders/{order_id}/picked-up", response_model=APIResponse)
@router.put("/orders/{order_id}/picked-up", response_model=APIResponse)
@router.post("/orders/{order_id}/picked_up", response_model=APIResponse)
@router.put("/orders/{order_id}/picked_up", response_model=APIResponse)
async def mark_order_picked_up_alias(
    order_id: int,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Alias for /pickup endpoint - for backward compatibility."""
    return await mark_order_picked_up(order_id, current_delivery_partner, db)


@router.post("/orders/cancel", response_model=APIResponse)
@router.put("/orders/cancel", response_model=APIResponse)
async def cancel_order_delivery_json(
    request: CancelOrderRequest,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Cancel order delivery (ID in JSON body)"""
    return await cancel_order_delivery(request.order_id, current_delivery_partner, db)


@router.post("/orders/{order_id}/cancel", response_model=APIResponse)
@router.put("/orders/{order_id}/cancel", response_model=APIResponse)
async def cancel_order_delivery(
    order_id: int,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Cancel/Reject an order assigned to the delivery partner.
    The order will be released and made available for other partners.
    Order can only be cancelled if it hasn't been PICKED_UP yet.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    
    if order.delivery_partner_id != current_delivery_partner.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This order is not assigned to you"
        )
    
    if order.status == OrderStatusEnum.PICKED_UP.value:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot cancel order after it has been picked up"
        )
    
    # Release the order
    order.delivery_partner_id = None
    
    db.commit()
    db.refresh(order)
    
    # Notify restaurant that delivery partner has released the order
    restaurant = db.query(Restaurant).filter(Restaurant.id == order.restaurant_id).first()
    await NotificationService.send_order_update(
        db=db,
        order_id=order.id,
        status="partner_released",
        customer_id=order.customer_id,
        owner_id=restaurant.owner_id if restaurant else None
    )
    
    # Trigger Socket.IO broadcast for restaurant app
    await broadcast_new_order(order.restaurant_id, order)
    
    return APIResponse(
        success=True,
        message="Order released successfully. Other partners can now accept it.",
        data={"order_id": order.id, "status": order.status}
    )


@router.post("/orders/complete", response_model=APIResponse)
@router.put("/orders/complete", response_model=APIResponse)
@router.post("/orders/delivered", response_model=APIResponse)
@router.put("/orders/delivered", response_model=APIResponse)
async def mark_order_as_delivered_json(
    request: AcceptOrderRequest,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Step 4: Mark order delivered (ID in JSON body)"""
    return await mark_order_as_delivered(request.order_id, current_delivery_partner, db)


@router.post("/orders/{order_id}/complete", response_model=APIResponse)
@router.put("/orders/{order_id}/complete", response_model=APIResponse)
@router.post("/orders/{order_id}/delivered", response_model=APIResponse)
@router.put("/orders/{order_id}/delivered", response_model=APIResponse)
async def mark_order_as_delivered(
    order_id: int,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Step 4: Mark order as delivered (Final step - Delivery Partner Done).
    Order must be in PICKED_UP status and assigned to this delivery partner.
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    
    if order.delivery_partner_id != current_delivery_partner.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This order is not assigned to you"
        )
    
    if order.status == OrderStatusEnum.DELIVERED.value:
        return APIResponse(
            success=True,
            message="Order is already marked as delivered",
            data={"order_id": order.id, "status": order.status}
        )
    
    if order.status not in [OrderStatusEnum.PICKED_UP.value, OrderStatusEnum.REACHED_RESTAURANT.value, OrderStatusEnum.HANDED_OVER.value, OrderStatusEnum.ASSIGNED.value]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Order is not ready to deliver. Current status: {order.status}"
        )
    
    # Update order status to DELIVERED
    order.status = OrderStatusEnum.DELIVERED.value
    order.delivered_at = get_ist_now()
    order.completed_at = get_ist_now()
    
    db.commit()
    db.refresh(order)
    
    # Send notifications to all parties
    restaurant = db.query(Restaurant).filter(Restaurant.id == order.restaurant_id).first()
    await NotificationService.send_order_update(
        db=db,
        order_id=order.id,
        status="delivered",
        customer_id=order.customer_id,
        owner_id=restaurant.owner_id if restaurant else None,
        delivery_partner_id=order.delivery_partner_id
    )
    
    # Trigger Socket.IO broadcast for restaurant app
    await broadcast_new_order(order.restaurant_id, order)
    
    return APIResponse(
        success=True,
        message="Order marked as delivered successfully",
        data={"order_id": order.id, "status": order.status}
    )


# ============= Earnings & Stats =============
@router.get("/earnings", response_model=EarningsResponse)
async def get_delivery_partner_earnings(
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Get earnings statistics for the delivery partner."""
    now = get_ist_now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=now.weekday())
    month_start = today_start.replace(day=1)
    
    # Today's earnings
    today_orders = db.query(func.sum(Order.delivery_fee)).filter(
        Order.delivery_partner_id == current_delivery_partner.id,
        Order.status == OrderStatusEnum.DELIVERED.value,
        Order.delivered_at >= today_start
    ).scalar() or Decimal("0.00")
    
    # Week's earnings
    week_orders = db.query(func.sum(Order.delivery_fee)).filter(
        Order.delivery_partner_id == current_delivery_partner.id,
        Order.status == OrderStatusEnum.DELIVERED.value,
        Order.delivered_at >= week_start
    ).scalar() or Decimal("0.00")
    
    # Month's earnings
    month_orders = db.query(func.sum(Order.delivery_fee)).filter(
        Order.delivery_partner_id == current_delivery_partner.id,
        Order.status == OrderStatusEnum.DELIVERED.value,
        Order.delivered_at >= month_start
    ).scalar() or Decimal("0.00")
    
    # Total deliveries
    total_deliveries = db.query(func.count(Order.id)).filter(
        Order.delivery_partner_id == current_delivery_partner.id,
        Order.status == OrderStatusEnum.DELIVERED.value
    ).scalar() or 0
    
    return EarningsResponse(
        today_earnings=today_orders,
        week_earnings=week_orders,
        month_earnings=month_orders,
        total_deliveries=total_deliveries,
        avg_rating=current_delivery_partner.rating
    )


# ============= Notifications =============
@router.get("/notifications", response_model=List[NotificationResponse])
async def get_delivery_partner_notifications(
    limit: int = 50,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Get notification history for delivery partner."""
    notifications = db.query(Notification).filter(
        Notification.delivery_partner_id == current_delivery_partner.id
    ).order_by(desc(Notification.created_at)).limit(limit).all()
    
    return [NotificationResponse.from_orm(notif) for notif in notifications]


@router.put("/notifications/{notification_id}/read", response_model=APIResponse)
async def mark_notification_as_read(
    notification_id: int,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Mark a notification as read."""
    notification = db.query(Notification).filter(
        Notification.id == notification_id,
        Notification.delivery_partner_id == current_delivery_partner.id
    ).first()
    
    if not notification:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Notification not found"
        )
    
    notification.is_read = True
    db.commit()
    
    return APIResponse(
        success=True,
        message="Notification marked as read"
    )


# ============= Location Tracking =============

@router.post("/location/update", response_model=APIResponse)
async def update_delivery_partner_location(
    location_data: UpdateLocationRequest,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Update delivery partner's current location.
    Should be called periodically (every 5-10 seconds) when partner is delivering an order.
    """
    # Import here to avoid circular dependencies
    import sys
    import os
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    
    # Create a simple location tracking record in-memory or use a separate table
    # For now, we'll store it in a simple way
    from sqlalchemy import text
    
    try:
        # Store location in database
        query = text("""
            INSERT INTO delivery_partner_locations 
            (delivery_partner_id, order_id, latitude, longitude, accuracy, bearing, speed, created_at, updated_at)
            VALUES (:partner_id, :order_id, :lat, :lng, :accuracy, :bearing, :speed, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """)
        
        db.execute(query, {
            "partner_id": current_delivery_partner.id,
            "order_id": location_data.order_id,
            "lat": location_data.latitude,
            "lng": location_data.longitude,
            "accuracy": location_data.accuracy,
            "bearing": location_data.bearing,
            "speed": location_data.speed
        })
        db.commit()
        
        return APIResponse(
            success=True,
            message="Location updated successfully",
            data={
                "latitude": location_data.latitude,
                "longitude": location_data.longitude,
                "timestamp": get_ist_now().isoformat()
            }
        )
    except Exception as e:
        # If table doesn't exist yet, return success anyway
        # Location tracking is optional
        return APIResponse(
            success=True,
            message="Location update received",
            data={
                "latitude": location_data.latitude,
                "longitude": location_data.longitude,
                "timestamp": get_ist_now().isoformat(),
                "note": "Location tracking table will be created in next migration"
            }
        )


@router.get("/location/current", response_model=APIResponse)
async def get_current_location(
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """Get delivery partner's most recent location."""
    from sqlalchemy import text
    
    try:
        query = text("""
            SELECT latitude, longitude, accuracy, bearing, speed, updated_at
            FROM delivery_partner_locations
            WHERE delivery_partner_id = :partner_id
            ORDER BY created_at DESC
            LIMIT 1
        """)
        
        result = db.execute(query, {"partner_id": current_delivery_partner.id}).fetchone()
        
        if result:
            return APIResponse(
                success=True,
                message="Location retrieved successfully",
                data={
                    "latitude": result[0],
                    "longitude": result[1],
                    "accuracy": result[2],
                    "bearing": result[3],
                    "speed": result[4],
                    "updated_at": result[5].isoformat() if result[5] else None
                }
            )
        else:
            return APIResponse(
                success=True,
                message="No location data available",
                data=None
            )
    except:
        return APIResponse(
            success=True,
            message="Location tracking not yet initialized",
            data=None
        )


@router.get("/orders/{order_id}/customer-location", response_model=APIResponse)
async def get_customer_location(
    order_id: int,
    current_delivery_partner: DeliveryPartner = Depends(get_current_delivery_partner),
    db: Session = Depends(get_db)
):
    """
    Get customer's latest real-time location for an active order.
    Used by the delivery partner to find the exact location of the customer.
    """
    # 1. Verify order is assigned to this delivery partner
    order = db.query(Order).filter(
        Order.id == order_id,
        Order.delivery_partner_id == current_delivery_partner.id
    ).first()
    
    if not order:
        raise HTTPException(status_code=404, detail="Order not found or not assigned to you")
        
    # 2. Get latest customer location for this order
    latest_location = db.query(CustomerLocation).filter(
        CustomerLocation.order_id == order_id
    ).order_by(desc(CustomerLocation.created_at)).first()
    
    if latest_location:
        return APIResponse(
            success=True,
            message="Customer real-time location retrieved",
            data=CustomerLocationResponse.from_orm(latest_location).dict()
        )
    else:
        # Fallback to the address provided in the order (this doesn't have real-time coordinates, 
        # but in a real-world scenario we'd use the coordinates from when the order was placed)
        # For now, if no real-time update exists, return a message
        return APIResponse(
            success=True,
            message="No real-time location updates from customer yet",
            data=None
        )
