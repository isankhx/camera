import time, os, cv2

class VisionProcessor:
    def __init__(self):
        self.enabled={'motion':False,'qr':False,'aruco':False,'yolo':False}; self.prev=None; self.last={}; self.events=[]; self.model=None; self.model_error=None
    def configure(self, data):
        for k in self.enabled:
            if k in data: self.enabled[k]=bool(data[k])
    def process(self, jpeg):
        arr=cv2.imdecode(__import__('numpy').frombuffer(jpeg,dtype='uint8'),cv2.IMREAD_COLOR)
        if arr is None: return
        h,w=arr.shape[:2]; result={'width':w,'height':h,'motion':False,'qr':None,'aruco':[],'timestamp':time.time()}
        gray=cv2.cvtColor(arr,cv2.COLOR_BGR2GRAY)
        if self.enabled['motion']:
            small=cv2.resize(gray,(320,240)); blur=cv2.GaussianBlur(small,(21,21),0)
            if self.prev is not None:
                diff=cv2.absdiff(self.prev,blur); thresh=cv2.threshold(diff,25,255,cv2.THRESH_BINARY)[1]
                thresh=cv2.dilate(thresh,None,iterations=2); result['motion']=cv2.countNonZero(thresh)>900
            self.prev=blur
        if self.enabled['qr']:
            try:
                value, points, _=cv2.QRCodeDetector().detectAndDecode(arr)
                if value: result['qr']=value
            except cv2.error: pass
        if self.enabled['yolo']:
            model_path=os.getenv('CAM_YOLO_MODEL','')
            if not model_path: result['yolo_error']='Set CAM_YOLO_MODEL to a local .pt model file'
            else:
                try:
                    if self.model is None:
                        from ultralytics import YOLO
                        self.model=YOLO(model_path)
                    pred=self.model.track(arr,persist=True,verbose=False,conf=0.35)
                    boxes=pred[0].boxes
                    result['objects']=[]
                    if boxes is not None:
                        for box in boxes:
                            xyxy=box.xyxy[0].tolist(); cls=int(box.cls[0]); conf=float(box.conf[0])
                            tid=int(box.id[0]) if box.id is not None else None
                            result['objects'].append({'class':self.model.names.get(cls,str(cls)),'confidence':round(conf,3),'track_id':tid,'bbox':[round(v,1) for v in xyxy]})
                except Exception as exc: result['yolo_error']=str(exc)
        if self.enabled['aruco']:
            try:
                aruco=cv2.aruco; dictionary=aruco.getPredefinedDictionary(aruco.DICT_4X4_250)
                corners, ids, _=aruco.detectMarkers(gray,dictionary)
                if ids is not None: result['aruco']=[{'id':int(i),'corners':c.reshape(-1,2).round(1).tolist()} for i,c in zip(ids.flatten(),corners)]
            except (AttributeError, cv2.error): result['aruco_error']='OpenCV contrib (aruco) is unavailable'
        self.last=result
        if result['motion'] or result['qr'] or result['aruco']:
            self.events.append(result); self.events=self.events[-100:]
