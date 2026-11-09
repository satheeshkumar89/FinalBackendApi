from fastapi import APIRouter, Depends, HTTPException, status, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session
from typing import List
from datetime import datetime
from app.database import get_db
from app.dependencies import get_current_restaurant
from app.schemas import OrderResponse, OrderStatusUpdate, APIResponse, OrderSummaryResponse, AcceptOrderRequest, RejectOrderRequest, CancelOrderRequest
from app.models import Restaurant, Order, OrderStatusEnum
from app.utils.timezone import get_ist_now
# from app.socket_manager import emit_order_update
import json


router = APIRouter(prefix="/orders", tags=["Orders"])


# WebSocket connection manager
class ConnectionManager:
    def __init__(self):
        self.active_connections: dict[int, List[WebSocket]] = {}
    
    async def connect(self, websocket: WebSocket, restaurant_id: int):
        await websocket.accept()
        if restaurant_id not in self.active_connections:
            self.active_connections[restaurant_id] = []
        self.active_connections[restaurant_id].append(websocket)
    
    def disconnect(self, websocket: WebSocket, restaurant_id: int):
        if restaurant_id in self.active_connections:
            self.active_connections[restaurant_id].remove(websocket)
    
    async def send_to_restaurant(self, restaurant_id: int, message: dict):
        if restaurant_id in self.active_connections:
            for connection in self.active_connections[restaurant_id]:
                try:
                    await connection.send_json(message)
                except:
                    pass


manager = ConnectionManager()


def map_to_order_summary(order: Order) -> dict:
    """Map order to summary response"""
    item_count = 0
    if order.items:
        item_count = sum(item.quantity for item in order.items)
        
    return {
        "order_id": order.id,
        "item_count": item_count,
        "total_amount": order.total_amount,
        "created_at": order.created_at,
        "payment_method": order.payment_method,
        "status": order.status
    }


@router.get("/new", response_model=APIResponse)
def get_new_orders(
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Get all pending orders waiting for restaurant acceptance"""
    orders = db.query(Order).filter(
        Order.restaurant_id == restaurant.id,
        Order.status == OrderStatusEnum.PENDING.value
    ).order_by(Order.created_at.desc()).all()
    
    return APIResponse(
        success=True,
        message="New orders retrieved successfully",
        data={
            "orders": [map_to_order_summary(order) for order in orders]
        }
    )


@router.get("/ongoing", response_model=APIResponse)
def get_ongoing_orders(
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Get all ongoing orders (accepted, preparing, ready)"""
    orders = db.query(Order).filter(
        Order.restaurant_id == restaurant.id,
        Order.status.in_([
            OrderStatusEnum.ACCEPTED.value,
            OrderStatusEnum.PREPARING.value,
            OrderStatusEnum.READY.value,
            OrderStatusEnum.HANDED_OVER.value,
            OrderStatusEnum.ASSIGNED.value,
            OrderStatusEnum.REACHED_RESTAURANT.value,
            OrderStatusEnum.PICKED_UP.value
        ])
    ).order_by(Order.created_at.desc()).all()
    
    return APIResponse(
        success=True,
        message="Ongoing orders retrieved successfully",
        data={
            "orders": [map_to_order_summary(order) for order in orders]
        }
    )


@router.get("/completed", response_model=APIResponse)
def get_completed_orders(
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Get all completed orders (handed over, delivered, rejected, cancelled)"""
    orders = db.query(Order).filter(
        Order.restaurant_id == restaurant.id,
        Order.status.in_([
            OrderStatusEnum.HANDED_OVER.value,
            OrderStatusEnum.ASSIGNED.value,
            OrderStatusEnum.REACHED_RESTAURANT.value,
            OrderStatusEnum.PICKED_UP.value,
            OrderStatusEnum.DELIVERED.value,
            OrderStatusEnum.REJECTED.value,
            OrderStatusEnum.CANCELLED.value
        ])
    ).order_by(Order.created_at.desc()).limit(50).all()
    
    return APIResponse(
        success=True,
        message="Completed orders retrieved successfully",
        data={
            "orders": [map_to_order_summary(order) for order in orders]
        }
    )


@router.get("/fetch", response_model=APIResponse)
def fetch_orders(
    status: str,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """
    Unified endpoint to fetch orders by status.
    Supported statuses: new, ongoing, completed
    """
    if status == "new":
        return get_new_orders(restaurant, db)
    elif status == "ongoing":
        return get_ongoing_orders(restaurant, db)
    elif status == "completed":
        return get_completed_orders(restaurant, db)
    else:
        # Fallback for any other specific status strings your app might send
        orders = db.query(Order).filter(
            Order.restaurant_id == restaurant.id,
            Order.status == status
        ).order_by(Order.created_at.desc()).all()
        
        return APIResponse(
            success=True,
            message=f"Orders with status '{status}' retrieved successfully",
            data={
                "orders": [map_to_order_summary(order) for order in orders]
            }
        )


from app.services.notification_service import NotificationService

# Helper to handle status updates
async def update_order_status_helper(
    order_id: int,
    new_status: OrderStatusEnum,
    restaurant_id: int,
    db: Session,
    timestamp_field: str = None
):
    order = db.query(Order).filter(
        Order.id == order_id,
        Order.restaurant_id == restaurant_id
    ).first()
    
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    # ── Business-rule guard: HANDED_OVER requires an assigned delivery partner ──
    if new_status == OrderStatusEnum.HANDED_OVER:
        # 1. A delivery partner must have accepted (delivery_partner_id is set)
        if not order.delivery_partner_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Cannot hand over order: no delivery partner has accepted this order yet. "
                    "Wait until a delivery partner is assigned before handing over."
                )
            )
        # 2. The order must be in ASSIGNED or REACHED_RESTAURANT status
        allowed_for_handover = [
            OrderStatusEnum.ASSIGNED.value,
            OrderStatusEnum.REACHED_RESTAURANT.value,
        ]
        if order.status not in allowed_for_handover:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Cannot hand over order in current status '{order.status}'. "
                    f"Order must be in 'assigned' or 'reached_restaurant' status first."
                )
            )
    # ────────────────────────────────────────────────────────────────────────────

    # Update status (ensure lowercase string for DB consistency)
    order.status = new_status.value if hasattr(new_status, 'value') else str(new_status).lower()
    
    # Update timestamp if specified
    if timestamp_field:
        setattr(order, timestamp_field, get_ist_now())
        
    # Special case for delivered
    if new_status == OrderStatusEnum.DELIVERED:
        order.completed_at = get_ist_now()
        
    db.commit()
    db.refresh(order)
    
    # Broadcast to restaurant WebSocket
    await broadcast_new_order(restaurant_id, order)
    
    # Send FCM notification and save to DB
    await NotificationService.send_order_update(
        db=db,
        order_id=order.id,
        status=new_status.value,
        customer_id=order.customer_id,
        owner_id=order.restaurant.owner_id if order.restaurant else None,
        delivery_partner_id=order.delivery_partner_id
    )
    
    # Broadcast to Socket.IO
    # from app.schemas import OrderResponse
    # order_data = OrderResponse.from_orm(order).dict()
    # await emit_order_update(order_data, event_type=f"order_{new_status.value}")
    
    return APIResponse(
        success=True,
        message=f"Order marked as {new_status.value}",
        data=OrderResponse.from_orm(order).dict()
    )


@router.post("/accept", response_model=APIResponse)
@router.put("/accept", response_model=APIResponse)
async def accept_order_json(
    request: AcceptOrderRequest,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Accept an order (ID in JSON body) - Supports POST and PUT"""
    return await update_order_status_helper(
        request.order_id, 
        OrderStatusEnum.ACCEPTED, 
        restaurant.id, 
        db, 
        "accepted_at"
    )


@router.post("/{order_id}/accept", response_model=APIResponse)
@router.put("/{order_id}/accept", response_model=APIResponse)
async def accept_order(
    order_id: int,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Accept an order"""
    return await update_order_status_helper(
        order_id, 
        OrderStatusEnum.ACCEPTED, 
        restaurant.id, 
        db, 
        "accepted_at"
    )


@router.post("/preparing", response_model=APIResponse)
@router.put("/preparing", response_model=APIResponse)
async def preparing_order_json(
    request: AcceptOrderRequest,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Mark order as preparing (ID in JSON body) - Supports POST and PUT"""
    return await update_order_status_helper(
        request.order_id, 
        OrderStatusEnum.PREPARING, 
        restaurant.id, 
        db, 
        "preparing_at"
    )


@router.post("/{order_id}/preparing", response_model=APIResponse)
@router.put("/{order_id}/preparing", response_model=APIResponse)
async def preparing_order(
    order_id: int,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Mark order as preparing"""
    return await update_order_status_helper(
        order_id, 
        OrderStatusEnum.PREPARING, 
        restaurant.id, 
        db, 
        "preparing_at"
    )


@router.post("/ready", response_model=APIResponse)
@router.put("/ready", response_model=APIResponse)
async def ready_order_json(
    request: AcceptOrderRequest,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Mark order as ready (ID in JSON body) - Supports POST and PUT"""
    return await update_order_status_helper(
        request.order_id, 
        OrderStatusEnum.READY, 
        restaurant.id, 
        db, 
        "ready_at"
    )


@router.post("/{order_id}/ready", response_model=APIResponse)
@router.put("/{order_id}/ready", response_model=APIResponse)
async def ready_order(
    order_id: int,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Mark order as ready"""
    return await update_order_status_helper(
        order_id, 
        OrderStatusEnum.READY, 
        restaurant.id, 
        db, 
        "ready_at"
    )


@router.post("/pickedup", response_model=APIResponse)
@router.put("/pickedup", response_model=APIResponse)
@router.post("/picked_up", response_model=APIResponse)
@router.put("/picked_up", response_model=APIResponse)
async def pickedup_order_json(
    request: AcceptOrderRequest,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Mark order as picked up (ID in JSON body) - Supports POST and PUT"""
    return await update_order_status_helper(
        request.order_id, 
        OrderStatusEnum.PICKED_UP, 
        restaurant.id, 
        db, 
        "pickedup_at"
    )


@router.post("/{order_id}/pickedup", response_model=APIResponse)
@router.put("/{order_id}/pickedup", response_model=APIResponse)
@router.post("/{order_id}/picked_up", response_model=APIResponse)
@router.put("/{order_id}/picked_up", response_model=APIResponse)
async def pickedup_order(
    order_id: int,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Mark order as picked up"""
    return await update_order_status_helper(
        order_id, 
        OrderStatusEnum.PICKED_UP, 
        restaurant.id, 
        db, 
        "pickedup_at"
    )


@router.post("/delivered", response_model=APIResponse)
@router.put("/delivered", response_model=APIResponse)
async def delivered_order_json(
    request: AcceptOrderRequest,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Mark order as delivered (ID in JSON body) - Supports POST and PUT"""
    return await update_order_status_helper(
        request.order_id, 
        OrderStatusEnum.DELIVERED, 
        restaurant.id, 
        db, 
        "delivered_at"
    )


@router.post("/{order_id}/delivered", response_model=APIResponse)
@router.put("/{order_id}/delivered", response_model=APIResponse)
async def delivered_order(
    order_id: int,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Mark order as delivered"""
    return await update_order_status_helper(
        order_id, 
        OrderStatusEnum.DELIVERED, 
        restaurant.id, 
        db, 
        "delivered_at"
    )


@router.post("/handover", response_model=APIResponse)
@router.put("/handover", response_model=APIResponse)
@router.post("/handed_over", response_model=APIResponse)
@router.put("/handed_over", response_model=APIResponse)
async def handover_order_json(
    request: AcceptOrderRequest,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Mark order as handed over (ID in JSON body) - Supports POST and PUT"""
    return await update_order_status_helper(
        request.order_id, 
        OrderStatusEnum.HANDED_OVER, 
        restaurant.id, 
        db, 
        "handed_over_at"
    )


@router.post("/{order_id}/handover", response_model=APIResponse)
@router.put("/{order_id}/handover", response_model=APIResponse)
@router.post("/{order_id}/handed_over", response_model=APIResponse)
@router.put("/{order_id}/handed_over", response_model=APIResponse)
async def handover_order(
    order_id: int,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Mark order as handed over to delivery partner (Step 4: Restaurant Done)"""
    return await update_order_status_helper(
        order_id, 
        OrderStatusEnum.HANDED_OVER, 
        restaurant.id, 
        db, 
        "handed_over_at"
    )


@router.post("/reject", response_model=APIResponse)
@router.put("/reject", response_model=APIResponse)
async def reject_order_json(
    request: RejectOrderRequest,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Reject an order (ID and reason in JSON body)"""
    return await reject_order(request.order_id, OrderStatusUpdate(status=OrderStatusEnum.REJECTED, rejection_reason=request.rejection_reason), restaurant, db)


@router.post("/{order_id}/reject", response_model=APIResponse)
@router.put("/{order_id}/reject", response_model=APIResponse)
async def reject_order(
    order_id: int,
    status_update: OrderStatusUpdate,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Reject an order"""
    try:
        order = db.query(Order).filter(
            Order.id == order_id,
            Order.restaurant_id == restaurant.id
        ).first()
        
        if not order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found"
            )
        
        order.status = OrderStatusEnum.REJECTED
        order.rejected_at = get_ist_now()
        order.rejection_reason = status_update.rejection_reason
        db.commit()
        db.refresh(order)
        
        # Send notification to customer
        await NotificationService.send_order_update(
            db=db,
            order_id=order.id,
            status="rejected",
            customer_id=order.customer_id
        )
        
        # Broadcast update
        await broadcast_new_order(restaurant.id, order)
        
        return APIResponse(
            success=True,
            message="Order rejected successfully",
            data=OrderResponse.from_orm(order).dict()
        )
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to reject order: {str(e)}"
        )


@router.post("/cancel", response_model=APIResponse)
@router.put("/cancel", response_model=APIResponse)
async def cancel_order_json(
    request: CancelOrderRequest,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Cancel an order (ID and reason in JSON body)"""
    return await cancel_order(request.order_id, restaurant, db)


@router.post("/{order_id}/cancel", response_model=APIResponse)
@router.put("/{order_id}/cancel", response_model=APIResponse)
async def cancel_order(
    order_id: int,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Cancel an order"""
    try:
        order = db.query(Order).filter(
            Order.id == order_id,
            Order.restaurant_id == restaurant.id
        ).first()
        
        if not order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found"
            )
        
        order.status = OrderStatusEnum.CANCELLED
        order.rejected_at = get_ist_now() # Use rejected_at as generic terminal stamp if cancelled_at not present
        db.commit()
        db.refresh(order)
        
        # Send notification to customer
        await NotificationService.send_order_update(
            db=db,
            order_id=order.id,
            status="cancelled",
            customer_id=order.customer_id
        )
        
        # Broadcast update
        await broadcast_new_order(restaurant.id, order)
        
        return APIResponse(
            success=True,
            message="Order cancelled successfully",
            data=OrderResponse.from_orm(order).dict()
        )
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to cancel order: {str(e)}"
        )


@router.get("/{order_id}", response_model=APIResponse)
def get_order_details(
    order_id: int,
    restaurant: Restaurant = Depends(get_current_restaurant),
    db: Session = Depends(get_db)
):
    """Get order details"""
    order = db.query(Order).filter(
        Order.id == order_id,
        Order.restaurant_id == restaurant.id
    ).first()
    
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    
    # Calculate subtotal
    subtotal = sum(item.price * item.quantity for item in order.items)
    
    # Construct response
    order_details = {
        "order_id": order.id,
        "order_number": order.order_number,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "delivery_address": order.delivery_address,
        "status": order.status,
        "items": [OrderResponse.from_orm(order).items] if hasattr(OrderResponse.from_orm(order), 'items') else [item for item in order.items], # Use ORM relationship directly
        "special_instructions": order.special_instructions,
        "subtotal": subtotal,
        "tax_amount": order.tax_amount,
        "delivery_fee": order.delivery_fee,
        "discount_amount": order.discount_amount,
        "total_amount": order.total_amount,
        "payment_method": order.payment_method,
        "payment_status": order.payment_status,
        "timeline": {
            "created_at": order.created_at,
            "accepted_at": order.accepted_at,
            "preparing_at": order.preparing_at,
            "ready_at": order.ready_at,
            "pickedup_at": order.pickedup_at,
            "delivered_at": order.delivered_at,
            "rejected_at": order.rejected_at,
            "completed_at": order.completed_at or order.estimated_delivery_time
        }
    }
    
    # Fix items serialization - include item name from menu_item relationship
    items_data = []
    for item in order.items:
        menu_item = item.menu_item  # relationship: OrderItem → MenuItem
        items_data.append({
            "id": item.id,
            "menu_item_id": item.menu_item_id,
            "name": menu_item.name if menu_item else None,
            "image_url": menu_item.image_url if menu_item else None,
            "is_vegetarian": menu_item.is_vegetarian if menu_item else None,
            "quantity": item.quantity,
            "price": item.price,
            "special_instructions": item.special_instructions
        })
    order_details["items"] = items_data
    
    return APIResponse(
        success=True,
        message="Order details retrieved successfully",
        data=order_details
    )


@router.websocket("/live")
async def websocket_live_orders(
    websocket: WebSocket,
    token: str,
    db: Session = Depends(get_db)
):
    """WebSocket endpoint for live order updates"""
    try:
        # Verify token and get restaurant
        from app.services.jwt_service import verify_token
        payload = verify_token(token)
        
        if not payload:
            await websocket.close(code=1008)
            return
        
        owner_id = payload.get("owner_id")
        if not owner_id:
            await websocket.close(code=1008)
            return
        
        # Get restaurant
        from app.models import Owner
        owner = db.query(Owner).filter(Owner.id == owner_id).first()
        if not owner:
            await websocket.close(code=1008)
            return
        
        restaurant = db.query(Restaurant).filter(
            Restaurant.owner_id == owner.id
        ).first()
        
        if not restaurant:
            await websocket.close(code=1008)
            return
        
        # Connect to WebSocket
        await manager.connect(websocket, restaurant.id)
        
        try:
            while True:
                # Wait for messages (keep connection alive)
                data = await websocket.receive_text()
                
                # Handle ping/pong
                if data == "ping":
                    await websocket.send_text("pong")
        
        except WebSocketDisconnect:
            manager.disconnect(websocket, restaurant.id)
    
    except Exception as e:
        print(f"WebSocket error: {e}")
        try:
            await websocket.close()
        except:
            pass


# Helper function to broadcast new orders (to be called when new order is created)
# Helper function to broadcast order updates
async def broadcast_new_order(restaurant_id: int, order: Order, event_type: str = None):
    """
    Broadcast order update to restaurant's WebSocket connections.
    If event_type is not provided, it is inferred from the order status.
    """
    if not event_type:
        status_to_event = {
            OrderStatusEnum.PENDING.value: "new_order",
            OrderStatusEnum.ACCEPTED.value: "order_accepted",
            OrderStatusEnum.PREPARING.value: "preparing",
            OrderStatusEnum.READY.value: "ready",
            OrderStatusEnum.HANDED_OVER.value: "handed_over",
            OrderStatusEnum.ASSIGNED.value: "delivery_assigned",
            OrderStatusEnum.REACHED_RESTAURANT.value: "delivery_reached",
            OrderStatusEnum.PICKED_UP.value: "pickedup",
            OrderStatusEnum.DELIVERED.value: "delivered",
            OrderStatusEnum.REJECTED.value: "order_rejected",
            OrderStatusEnum.CANCELLED.value: "order_cancelled"
        }
        event_type = status_to_event.get(order.status, "order_update")

    message = {
        "type": event_type,
        "order": OrderResponse.from_orm(order).dict()
    }
    await manager.send_to_restaurant(restaurant_id, message)
