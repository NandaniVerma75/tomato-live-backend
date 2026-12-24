from decimal import Decimal
from typing import Literal
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

class Point(BaseModel):
    lat: float = Field(ge=-90,le=90,allow_inf_nan=False,validation_alias=AliasChoices("lat","latitude"))
    lng: float = Field(ge=-180,le=180,allow_inf_nan=False,validation_alias=AliasChoices("lng","lon","longitude"))

class ActorSeed(BaseModel):
    riders: int=Field(default=0,ge=0,le=500)
    restaurants: int=Field(default=0,ge=0,le=500)
    customers: int=Field(default=0,ge=0,le=500)
    near: Point
    rider_capacity: int=Field(default=2,ge=1,le=10)

class CreateOrder(BaseModel):
    model_config=ConfigDict(extra="allow")
    restaurant_id: str=Field(min_length=1,max_length=128,validation_alias=AliasChoices("restaurant_id","restaurantId"))
    customer_id: str|None=Field(default=None,validation_alias=AliasChoices("customer_id","customerId"))
    items: list[dict]=Field(default_factory=list,max_length=100)
    total: Decimal|None=Field(default=None,gt=0,le=1000000,max_digits=9,decimal_places=2,validation_alias=AliasChoices("total","amount","total_amount","totalAmount"))
    pickup: Point|None=Field(default=None,validation_alias=AliasChoices("pickup","pickup_location","restaurant_location","pickupLocation"))
    delivery: Point|None=Field(default=None,validation_alias=AliasChoices("delivery","drop","dropoff","drop_off","dropoff_location","delivery_location","customer_location","deliveryLocation","dropoffLocation"))
    pickup_lat: float|None=None
    pickup_lng: float|None=None
    delivery_lat: float|None=None
    delivery_lng: float|None=None

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, data):
        if not isinstance(data,dict): return data
        data=dict(data)
        for target, keys in {
            "pickup": [("pickup_lat","pickup_lng"),("restaurant_lat","restaurant_lng")],
            "delivery": [("delivery_lat","delivery_lng"),("dropoff_lat","dropoff_lng"),("drop_lat","drop_lng"),("customer_lat","customer_lng")],
        }.items():
            if target not in data:
                for a,b in keys:
                    if a in data and b in data:
                        data[target]={"lat":data[a],"lng":data[b]}
                        break
        return data

class StatusChange(BaseModel):
    status: str=Field(min_length=1,max_length=30,validation_alias=AliasChoices("status","new_status","newStatus"))

class PaymentData(BaseModel):
    order_id: str=Field(min_length=1,max_length=128)
    amount: Decimal=Field(gt=0,le=1000000,max_digits=9,decimal_places=2)

class PaymentEvent(BaseModel):
    id: str=Field(min_length=1,max_length=128)
    type: Literal["payment.succeeded"]
    data: PaymentData

class SupportQuestion(BaseModel):
    order_id: str=Field(min_length=1,max_length=128,validation_alias=AliasChoices("order_id","orderId"))
    question: str=Field(min_length=1,max_length=1000,validation_alias=AliasChoices("question","message","query"))

class AdminLogin(BaseModel):
    secret: str=Field(min_length=1,max_length=512)
