"""Every customer-facing sentence the bot can send, in en / hinglish / hi / ta.

The LLM never writes customer text. Replies are assembled from these reviewed templates, so the bot
cannot promise a refund, a discount or free delivery. `render` also runs a banned-phrase check as a
last guard (it matters for future templates and brand overrides).

Hindi is written with "hum" (we) forms, which are gender-neutral; Tamil uses the polite plural.
"""

import logging
import re
from datetime import date

from app.agent.dates import SlotWindow

log = logging.getLogger("agent.templates")

LANGS = ("en", "hinglish", "hi", "ta")

T: dict[str, dict[str, str]] = {
    # ------------------------------------------------------------------ openers (one per reason code)
    "opener.CUSTOMER_NOT_REACHABLE": {
        "en": "{greeting}, this is {brand} delivery support. Our courier tried to deliver your order ({item}) but "
              "couldn't reach you. Do you still want it? If yes, tell us a day and time that suits you.",
        "hinglish": "{greeting}, yeh {brand} delivery support hai. Courier ne aapka order ({item}) deliver karne "
                    "ki koshish ki, par aapse baat nahi ho payi. Kya aapko abhi bhi yeh order chahiye? Haan, to apni "
                    "suvidha ka din aur time bataiye.",
        "hi": "{greeting}, यह {brand} डिलीवरी सपोर्ट है। कूरियर ने आपका ऑर्डर ({item}) डिलीवर करने की कोशिश की, "
              "लेकिन आपसे संपर्क नहीं हो पाया। क्या आपको अभी भी यह ऑर्डर चाहिए? हाँ, तो अपनी सुविधा का दिन और समय बताइए।",
        "ta": "{greeting}, இது {brand} டெலிவரி உதவி மையம். உங்கள் ஆர்டரை ({item}) டெலிவரி செய்ய கூரியர் "
              "முயன்றார், ஆனால் உங்களைத் தொடர்பு கொள்ள முடியவில்லை. இந்த ஆர்டர் இன்னும் உங்களுக்கு வேண்டுமா? "
              "வேண்டுமென்றால், உங்களுக்கு வசதியான நாள் மற்றும் நேரத்தைச் சொல்லுங்கள்.",
    },
    "opener.ADDRESS_ISSUE": {
        "en": "{greeting}, this is {brand} delivery support. Our courier couldn't find your address for your order "
              "({item}). Please share the full address with house/flat number, landmark and 6-digit pincode.",
        "hinglish": "{greeting}, yeh {brand} delivery support hai. Courier ko aapke order ({item}) ka address nahi "
                    "mila. Please poora address bhejiye: ghar/flat number, landmark aur 6 digit ka pincode.",
        "hi": "{greeting}, यह {brand} डिलीवरी सपोर्ट है। कूरियर को आपके ऑर्डर ({item}) का पता नहीं मिल पाया। "
              "कृपया पूरा पता भेजिए: मकान/फ़्लैट नंबर, लैंडमार्क और 6 अंकों का पिनकोड।",
        "ta": "{greeting}, இது {brand} டெலிவரி உதவி மையம். உங்கள் ஆர்டருக்கான ({item}) முகவரியை கூரியரால் "
              "கண்டுபிடிக்க முடியவில்லை. வீடு/ஃப்ளாட் எண், அடையாளம் (லேண்ட்மார்க்) மற்றும் 6 இலக்க பின்கோடுடன் "
              "முழு முகவரியை அனுப்புங்கள்.",
    },
    "opener.FUTURE_DELIVERY_REQUESTED": {
        "en": "{greeting}, this is {brand} delivery support. You asked us to deliver your order ({item}) later. "
              "Which day and time suits you? We can come {days}: {windows}.",
        "hinglish": "{greeting}, yeh {brand} delivery support hai. Aapne order ({item}) baad mein mangwane ko kaha "
                    "tha. Aapke liye kaunsa din aur time theek rahega? Hum {days} aa sakte hain: {windows}.",
        "hi": "{greeting}, यह {brand} डिलीवरी सपोर्ट है। आपने ऑर्डर ({item}) बाद में मँगवाने को कहा था। आपके लिए "
              "कौन-सा दिन और समय ठीक रहेगा? हम {days} आ सकते हैं: {windows}।",
        "ta": "{greeting}, இது {brand} டெலிவரி உதவி மையம். உங்கள் ஆர்டரை ({item}) பின்னர் டெலிவரி செய்யச் "
              "சொன்னீர்கள். எந்த நாளும் நேரமும் உங்களுக்கு வசதி? நாங்கள் {days} வரலாம்: {windows}.",
    },
    "opener.CUSTOMER_REFUSED": {
        "en": "{greeting}, this is {brand} delivery support. Your order ({item}) was not accepted at the door. "
              "Would you like us to try delivering it again, or should we return it?",
        "hinglish": "{greeting}, yeh {brand} delivery support hai. Aapka order ({item}) delivery ke time accept "
                    "nahi hua. Kya hum dobara deliver karein, ya order wapas bhej dein?",
        "hi": "{greeting}, यह {brand} डिलीवरी सपोर्ट है। आपका ऑर्डर ({item}) डिलीवरी के समय स्वीकार नहीं किया गया। "
              "क्या हम इसे दोबारा डिलीवर करें, या ऑर्डर वापस भेज दें?",
        "ta": "{greeting}, இது {brand} டெலிவரி உதவி மையம். உங்கள் ஆர்டர் ({item}) டெலிவரியின் போது "
              "ஏற்கப்படவில்லை. மீண்டும் டெலிவரி செய்யலாமா, அல்லது ஆர்டரைத் திருப்பி அனுப்பலாமா?",
    },
    "opener.COD_NOT_READY": {
        "en": "{greeting}, this is {brand} delivery support. We couldn't deliver your order ({item}) because the cash "
              "payment of ₹{amount} wasn't ready. You can pay online instead (we'll send a secure link), or we can "
              "come again on another day. What would you prefer?",
        "hinglish": "{greeting}, yeh {brand} delivery support hai. ₹{amount} cash ready na hone ki wajah se aapka "
                    "order ({item}) deliver nahi ho paya. Aap online payment kar sakte hain (hum secure link "
                    "bhejenge), ya hum kisi aur din dobara aa sakte hain. Aap kya chahenge?",
        "hi": "{greeting}, यह {brand} डिलीवरी सपोर्ट है। ₹{amount} नकद तैयार न होने के कारण आपका ऑर्डर ({item}) "
              "डिलीवर नहीं हो पाया। आप ऑनलाइन भुगतान कर सकते हैं (हम सुरक्षित लिंक भेजेंगे), या हम किसी और दिन दोबारा "
              "आ सकते हैं। आप क्या चाहेंगे?",
        "ta": "{greeting}, இது {brand} டெலிவரி உதவி மையம். ₹{amount} பணம் தயாராக இல்லாததால் உங்கள் ஆர்டரை "
              "({item}) டெலிவரி செய்ய முடியவில்லை. நீங்கள் ஆன்லைனில் பணம் செலுத்தலாம் (பாதுகாப்பான லிங்க் "
              "அனுப்புவோம்), அல்லது வேறொரு நாளில் மீண்டும் வரலாம். உங்களுக்கு எது வசதி?",
    },
    "opener.default": {
        "en": "{greeting}, this is {brand} delivery support. We couldn't deliver your order ({item}). "
              "Would you like us to try again, or should we return it?",
        "hinglish": "{greeting}, yeh {brand} delivery support hai. Aapka order ({item}) deliver nahi ho paya. "
                    "Kya hum dobara koshish karein, ya order wapas bhej dein?",
        "hi": "{greeting}, यह {brand} डिलीवरी सपोर्ट है। आपका ऑर्डर ({item}) डिलीवर नहीं हो पाया। क्या हम दोबारा "
              "कोशिश करें, या ऑर्डर वापस भेज दें?",
        "ta": "{greeting}, இது {brand} டெலிவரி உதவி மையம். உங்கள் ஆர்டரை ({item}) டெலிவரி செய்ய முடியவில்லை. "
              "மீண்டும் முயற்சிக்கலாமா, அல்லது ஆர்டரைத் திருப்பி அனுப்பலாமா?",
    },
    # ------------------------------------------------------------------ questions
    "ask.want": {
        "en": "Do you still want this order? If yes, tell us a day and time. If not, we can return it.",
        "hinglish": "Kya aapko yeh order abhi bhi chahiye? Haan, to din aur time bataiye. Agar nahi chahiye, to hum "
                    "ise wapas bhej sakte hain.",
        "hi": "क्या आपको यह ऑर्डर अभी भी चाहिए? हाँ, तो दिन और समय बताइए। अगर नहीं चाहिए, तो हम इसे वापस भेज सकते हैं।",
        "ta": "இந்த ஆர்டர் இன்னும் உங்களுக்கு வேண்டுமா? வேண்டுமென்றால் நாள் மற்றும் நேரத்தைச் சொல்லுங்கள். "
              "வேண்டாமென்றால், ஆர்டரைத் திருப்பி அனுப்பலாம்.",
    },
    "ask.choice": {
        "en": "Would you like us to try delivering again, or should we return the order?",
        "hinglish": "Kya hum dobara delivery karein, ya order wapas bhej dein?",
        "hi": "क्या हम दोबारा डिलीवरी करें, या ऑर्डर वापस भेज दें?",
        "ta": "மீண்டும் டெலிவரி செய்யலாமா, அல்லது ஆர்டரைத் திருப்பி அனுப்பலாமா?",
    },
    "ask.choice_cod": {
        "en": "Would you like to pay online, have us come again another day, or return the order?",
        "hinglish": "Kya aap online payment karna chahenge, hum kisi aur din aayein, ya order wapas bhej dein?",
        "hi": "क्या आप ऑनलाइन भुगतान करना चाहेंगे, हम किसी और दिन आएँ, या ऑर्डर वापस भेज दें?",
        "ta": "ஆன்லைனில் பணம் செலுத்த விரும்புகிறீர்களா, வேறொரு நாளில் வரலாமா, அல்லது ஆர்டரைத் திருப்பி அனுப்பலாமா?",
    },
    "ask.day": {
        "en": "Which day suits you? We can come {days}.",
        "hinglish": "Aapke liye kaunsa din theek rahega? Hum {days} aa sakte hain.",
        "hi": "आपके लिए कौन-सा दिन ठीक रहेगा? हम {days} आ सकते हैं।",
        "ta": "எந்த நாள் உங்களுக்கு வசதி? நாங்கள் {days} வரலாம்.",
    },
    "ask.slot": {
        "en": "What time on {day}? {windows}.",
        "hinglish": "{day} kis time? {windows}.",
        "hi": "{day} किस समय? {windows}।",
        "ta": "{day} எந்த நேரம்? {windows}.",
    },
    "ask.address": {
        "en": "Please share the full address with house/flat number, street, landmark and 6-digit pincode.",
        "hinglish": "Please poora address bhejiye: ghar/flat number, gali, landmark aur 6 digit ka pincode.",
        "hi": "कृपया पूरा पता भेजिए: मकान/फ़्लैट नंबर, गली, लैंडमार्क और 6 अंकों का पिनकोड।",
        "ta": "வீடு/ஃப்ளாட் எண், தெரு, அடையாளம் மற்றும் 6 இலக்க பின்கோடுடன் முழு முகவரியை அனுப்புங்கள்.",
    },
    "ask.pincode": {
        "en": "{pin} doesn't look like a valid pincode. A pincode has 6 digits. Could you check it?",
        "hinglish": "{pin} sahi pincode nahi lagta. Pincode mein 6 digit hote hain. Please ek baar check kar lijiye.",
        "hi": "{pin} सही पिनकोड नहीं लगता। पिनकोड में 6 अंक होते हैं। कृपया एक बार जाँच लीजिए।",
        "ta": "{pin} சரியான பின்கோடாகத் தெரியவில்லை. பின்கோடில் 6 இலக்கங்கள் இருக்கும். ஒருமுறை சரிபார்க்க முடியுமா?",
    },
    "ask.pincode_missing": {
        "en": "Thanks. What is the 6-digit pincode for this address?",
        "hinglish": "Dhanyavaad. Is address ka 6 digit ka pincode kya hai?",
        "hi": "धन्यवाद। इस पते का 6 अंकों का पिनकोड क्या है?",
        "ta": "நன்றி. இந்த முகவரியின் 6 இலக்க பின்கோடு என்ன?",
    },
    "ask.line1": {
        "en": "Thanks. Please also share the house/flat number and street for pincode {pin}.",
        "hinglish": "Dhanyavaad. Pincode {pin} ke saath ghar/flat number aur gali bhi bataiye.",
        "hi": "धन्यवाद। पिनकोड {pin} के साथ मकान/फ़्लैट नंबर और गली भी बताइए।",
        "ta": "நன்றி. பின்கோடு {pin}-க்கான வீடு/ஃப்ளாட் எண் மற்றும் தெருவையும் சொல்லுங்கள்.",
    },
    "ask.street": {
        "en": "Thanks. Which street and area is {line1} in? It helps the courier find you.",
        "hinglish": "Dhanyavaad. {line1} kis gali aur area mein hai? Isse courier aapko aasani se dhoondh payega.",
        "hi": "धन्यवाद। {line1} किस गली और इलाके में है? इससे कूरियर आपको आसानी से ढूँढ पाएगा।",
        "ta": "நன்றி. {line1} எந்தத் தெரு, எந்தப் பகுதியில் உள்ளது? கூரியர் உங்களைக் கண்டுபிடிக்க இது உதவும்.",
    },
    "ask.change": {
        "en": "Sure. What would you like to change?",
        "hinglish": "Zaroor. Aap kya badalna chahenge?",
        "hi": "ज़रूर। आप क्या बदलना चाहेंगे?",
        "ta": "சரி. எதை மாற்ற விரும்புகிறீர்கள்?",
    },
    "ask.address_or_rto": {
        "en": "Could you share another address we can deliver to, or should we return the order?",
        "hinglish": "Kya aap koi doosra address de sakte hain, ya hum order wapas bhej dein?",
        "hi": "क्या आप कोई दूसरा पता दे सकते हैं, या हम ऑर्डर वापस भेज दें?",
        "ta": "டெலிவரி செய்யக்கூடிய வேறு முகவரி தர முடியுமா, அல்லது ஆர்டரைத் திருப்பி அனுப்பலாமா?",
    },
    "ask.address_check": {
        "en": "If the address we have is right, tell us a day and time for the delivery. If not, send the correct "
              "full address with the 6-digit pincode.",
        "hinglish": "Agar hamare paas wala address sahi hai, to delivery ke liye din aur time bataiye. Agar nahi, to "
                    "6-digit pincode ke saath sahi poora address bhejiye.",
        "hi": "अगर हमारे पास वाला पता सही है, तो डिलीवरी के लिए दिन और समय बताइए। अगर नहीं, तो 6 अंकों के पिनकोड "
              "के साथ सही पूरा पता भेजिए।",
        "ta": "எங்களிடம் உள்ள முகவரி சரி என்றால், டெலிவரிக்கு நாள் மற்றும் நேரத்தைச் சொல்லுங்கள். "
              "இல்லையென்றால், 6 இலக்க பின்கோடுடன் சரியான முழு முகவரியை அனுப்புங்கள்.",
    },
    "ask.address_check.no_address": {
        "en": "If the address we have is right, tell us a day and time for the delivery. If not, our support team "
              "will help you.",
        "hinglish": "Agar hamare paas wala address sahi hai, to delivery ke liye din aur time bataiye. Agar nahi, to "
                    "hamari support team aapki madad karegi.",
        "hi": "अगर हमारे पास वाला पता सही है, तो डिलीवरी के लिए दिन और समय बताइए। अगर नहीं, तो हमारी सपोर्ट टीम "
              "आपकी मदद करेगी।",
        "ta": "எங்களிடம் உள்ள முகவரி சரி என்றால், டெலிவரிக்கு நாள் மற்றும் நேரத்தைச் சொல்லுங்கள். "
              "இல்லையென்றால், எங்கள் உதவிக் குழு உங்களுக்கு உதவும்.",
    },
    # ------------------------------------------------------------------ information
    "info.who": {
        "en": "This is {brand} delivery support, writing about your order ({item}): our courier could not deliver "
              "it. This is an automated chat; you can ask for a person at any time.",
        "hinglish": "Yeh {brand} delivery support hai. Aapke order ({item}) ke baare mein message kar rahe hain: "
                    "hamara courier ise deliver nahi kar paaya. Yeh automated chat hai; aap kabhi bhi kisi vyakti se "
                    "baat karne ko keh sakte hain.",
        "hi": "यह {brand} डिलीवरी सपोर्ट है। आपके ऑर्डर ({item}) के बारे में संदेश भेज रहे हैं: हमारा कूरियर इसे "
              "डिलीवर नहीं कर पाया। यह ऑटोमेटेड चैट है; आप कभी भी किसी व्यक्ति से बात करने को कह सकते हैं।",
        "ta": "இது {brand} டெலிவரி உதவி மையம். உங்கள் ஆர்டர் ({item}) பற்றி எழுதுகிறோம்: எங்கள் கூரியரால் அதை "
              "டெலிவரி செய்ய முடியவில்லை. இது தானியங்கி உரையாடல்; எப்போது வேண்டுமானாலும் ஒருவரிடம் பேசக் கேட்கலாம்.",
    },
    "info.slots": {
        "en": "Our delivery time windows are {windows}.",
        "hinglish": "Hamare delivery time slots hain: {windows}.",
        "hi": "हमारे डिलीवरी के समय हैं: {windows}।",
        "ta": "எங்கள் டெலிவரி நேரங்கள்: {windows}.",
    },
    "info.someone_else": {
        "en": "Please make sure someone is at the address to receive it.",
        "hinglish": "Kripya dhyan rakhiye ki address par koi ise lene ke liye maujood ho.",
        "hi": "कृपया ध्यान रखिए कि पते पर कोई इसे लेने के लिए मौजूद हो।",
        "ta": "இதைப் பெற முகவரியில் யாராவது இருப்பதை உறுதிசெய்யுங்கள்.",
    },
    "info.someone_else.cod": {
        "en": "Please make sure someone is at the address to receive it and pay ₹{amount}.",
        "hinglish": "Kripya dhyan rakhiye ki address par koi ise lene aur ₹{amount} dene ke liye maujood ho.",
        "hi": "कृपया ध्यान रखिए कि पते पर कोई इसे लेने और ₹{amount} देने के लिए मौजूद हो।",
        "ta": "இதைப் பெற்று ₹{amount} செலுத்த முகவரியில் யாராவது இருப்பதை உறுதிசெய்யுங்கள்.",
    },
    "info.where": {
        "en": "After the missed delivery, your order is back with our courier, waiting for a new delivery date.",
        "hinglish": "Delivery miss hone ke baad aapka order hamare courier ke paas hai, nayi delivery date ka "
                    "intezaar kar raha hai.",
        "hi": "डिलीवरी न हो पाने के बाद आपका ऑर्डर हमारे कूरियर के पास है और नई डिलीवरी तारीख का इंतज़ार कर रहा है।",
        "ta": "டெலிவரி தவறிய பிறகு, உங்கள் ஆர்டர் எங்கள் கூரியரிடம் உள்ளது; புதிய டெலிவரி தேதிக்காகக் காத்திருக்கிறது.",
    },
    "close.bye": {
        "en": "Okay. Message here any time to arrange the delivery.",
        "hinglish": "Theek hai. Delivery arrange karne ke liye kabhi bhi yahan message kijiye.",
        "hi": "ठीक है। डिलीवरी तय करने के लिए कभी भी यहाँ मैसेज कीजिए।",
        "ta": "சரி. டெலிவரியை ஏற்பாடு செய்ய எப்போது வேண்டுமானாலும் இங்கே செய்தி அனுப்புங்கள்.",
    },
    "close.bye.resolved": {
        "en": "Thank you. Bye!",
        "hinglish": "Dhanyavaad. Bye!",
        "hi": "धन्यवाद। नमस्ते!",
        "ta": "நன்றி. வணக்கம்!",
    },
    "info.courier_call": {
        "en": "Please keep your phone reachable around the delivery time, in case the courier calls.",
        "hinglish": "Delivery ke time apna phone chalu rakhiye, courier call kar sakta hai.",
        "hi": "डिलीवरी के समय अपना फ़ोन चालू रखिए, कूरियर फ़ोन कर सकता है।",
        "ta": "டெலிவரி நேரத்தில் உங்கள் போனை ஆன் செய்து வையுங்கள்; கூரியர் அழைக்கலாம்.",
    },
    "info.phone": {
        "en": "I can't check or change the phone number in this chat.",
        "hinglish": "Is chat mein hum phone number check ya change nahi kar sakte.",
        "hi": "इस चैट में हम फ़ोन नंबर जाँच या बदल नहीं सकते।",
        "ta": "இந்த உரையாடலில் தொலைபேசி எண்ணைச் சரிபார்க்கவோ மாற்றவோ முடியாது.",
    },
    "info.sorry_missed": {
        "en": "Sorry about the missed delivery.",
        "hinglish": "Delivery miss hone ke liye maafi chahte hain.",
        "hi": "डिलीवरी न हो पाने के लिए माफ़ी चाहते हैं।",
        "ta": "டெலிவரி தவறியதற்கு மன்னிக்கவும்.",
    },
    "clarify.help": {
        "en": "I'm the {brand} delivery assistant. I can help with {options}.",
        "hinglish": "Hum {brand} ke delivery assistant hain. Hum in mein madad kar sakte hain: {options}.",
        "hi": "हम {brand} के डिलीवरी असिस्टेंट हैं। हम इनमें मदद कर सकते हैं: {options}।",
        "ta": "நாங்கள் {brand} டெலிவரி உதவியாளர். இவற்றில் உதவ முடியும்: {options}.",
    },
    "info.address_on_file": {
        "en": "The address we have for this order is: {address}.",
        "hinglish": "Is order ke liye hamare paas yeh address hai: {address}.",
        "hi": "इस ऑर्डर के लिए हमारे पास यह पता है: {address}।",
        "ta": "இந்த ஆர்டருக்கு எங்களிடம் உள்ள முகவரி: {address}.",
    },
    "info.address_unknown": {
        "en": "We don't have a full address for this order.",
        "hinglish": "Is order ke liye hamare paas poora address nahi hai.",
        "hi": "इस ऑर्डर के लिए हमारे पास पूरा पता नहीं है।",
        "ta": "இந்த ஆர்டருக்கு எங்களிடம் முழு முகவரி இல்லை.",
    },
    "info.coverage": {
        "en": "I can't share a list of the areas we deliver to, but I can check any full address you send, "
              "with its 6-digit pincode.",
        "hinglish": "Delivery areas ki list hum share nahi kar sakte, lekin aap 6-digit pincode ke saath jo bhi "
                    "poora address bhejenge, hum use check kar lenge.",
        "hi": "डिलीवरी वाले इलाकों की सूची हम नहीं दे सकते, लेकिन आप 6 अंकों के पिनकोड के साथ जो भी पूरा पता "
              "भेजेंगे, हम उसे जाँच लेंगे।",
        "ta": "நாங்கள் டெலிவரி செய்யும் பகுதிகளின் பட்டியலைத் தர முடியாது, ஆனால் 6 இலக்க பின்கோடுடன் நீங்கள் "
              "அனுப்பும் எந்த முழு முகவரியையும் சரிபார்க்க முடியும்.",
    },
    "info.not_serviceable": {
        "en": "Sorry, we don't deliver to pincode {pin} yet.",
        "hinglish": "Maaf kijiye, pincode {pin} par abhi humari delivery nahi hoti.",
        "hi": "माफ़ कीजिए, पिनकोड {pin} पर अभी हमारी डिलीवरी नहीं होती।",
        "ta": "மன்னிக்கவும், பின்கோடு {pin}-க்கு இப்போது எங்கள் டெலிவரி இல்லை.",
    },
    "info.sunday": {
        "en": "We don't deliver on Sundays.",
        "hinglish": "Ravivaar ko delivery nahi hoti.",
        "hi": "रविवार को डिलीवरी नहीं होती।",
        "ta": "ஞாயிற்றுக்கிழமை டெலிவரி இல்லை.",
    },
    "info.too_far": {
        "en": "We can re-attempt delivery only until {last_day}.",
        "hinglish": "Hum {last_day} tak hi dobara delivery kar sakte hain.",
        "hi": "हम {last_day} तक ही दोबारा डिलीवरी कर सकते हैं।",
        "ta": "{last_day} வரை மட்டுமே மீண்டும் டெலிவரி செய்ய முடியும்.",
    },
    "info.slot_passed": {
        "en": "It's too late to deliver this {slot}.",
        "hinglish": "Aaj {slot} ki delivery ke liye ab der ho chuki hai.",
        "hi": "आज {slot} की डिलीवरी के लिए अब देर हो चुकी है।",
        "ta": "இன்று {slot} டெலிவரிக்கு நேரம் கடந்துவிட்டது.",
    },
    "info.night": {
        "en": "We deliver only between {first} and {last}.",
        "hinglish": "Hum sirf {first} se {last} ke beech delivery karte hain.",
        "hi": "हम सिर्फ़ {first} से {last} के बीच डिलीवरी करते हैं।",
        "ta": "நாங்கள் {first} முதல் {last} வரை மட்டுமே டெலிவரி செய்கிறோம்.",
    },
    "info.item": {
        "en": "Your order: {items}{amount_part}.",
        "hinglish": "Aapka order: {items}{amount_part}.",
        "hi": "आपका ऑर्डर: {items}{amount_part}।",
        "ta": "உங்கள் ஆர்டர்: {items}{amount_part}.",
    },
    "info.cod_amount": {
        "en": ", cash on delivery ₹{amount}",
        "hinglish": ", cash on delivery ₹{amount}",
        "hi": ", कैश ऑन डिलीवरी ₹{amount}",
        "ta": ", கேஷ் ஆன் டெலிவரி ₹{amount}",
    },
    # ------------------------------------------------------------------ confirmations
    "confirm.reattempt": {
        "en": "To confirm: we'll deliver on {day}, {window}. Is that correct?",
        "hinglish": "Confirm kar lein: hum {day}, {window} delivery karenge. Kya yeh sahi hai?",
        "hi": "पक्का कर लें: हम {day}, {window} डिलीवरी करेंगे। क्या यह सही है?",
        "ta": "உறுதிசெய்கிறோம்: {day}, {window} டெலிவரி செய்வோம். இது சரியா?",
    },
    "confirm.address": {
        "en": "To confirm the new address: {address}. Is that correct?",
        "hinglish": "Naya address confirm kar lein: {address}. Kya yeh sahi hai?",
        "hi": "नया पता पक्का कर लें: {address}। क्या यह सही है?",
        "ta": "புதிய முகவரியை உறுதிசெய்கிறோம்: {address}. இது சரியா?",
    },
    "confirm.prepaid": {
        "en": "Shall we switch this order to online payment? We'll send you a secure payment link for ₹{amount}.",
        "hinglish": "Kya hum is order ko online payment mein badal dein? Hum ₹{amount} ka secure payment link "
                    "bhejenge.",
        "hi": "क्या हम इस ऑर्डर को ऑनलाइन भुगतान में बदल दें? हम ₹{amount} का सुरक्षित पेमेंट लिंक भेजेंगे।",
        "ta": "இந்த ஆர்டரை ஆன்லைன் பேமெண்டாக மாற்றலாமா? ₹{amount}-க்கான பாதுகாப்பான பேமெண்ட் லிங்க் அனுப்புவோம்.",
    },
    "confirm.rto": {
        "en": "Should we cancel this delivery and return the order? Please reply yes to confirm.",
        "hinglish": "Kya hum yeh delivery cancel karke order wapas bhej dein? Confirm karne ke liye haan likhiye.",
        "hi": "क्या हम यह डिलीवरी रद्द करके ऑर्डर वापस भेज दें? पक्का करने के लिए हाँ लिखिए।",
        "ta": "இந்த டெலிவரியை ரத்து செய்து ஆர்டரைத் திருப்பி அனுப்பலாமா? உறுதிசெய்ய 'ஆம்' என்று பதில் அனுப்புங்கள்.",
    },
    # ------------------------------------------------------------------ outcomes
    "done.reattempt": {
        "en": "Done! Your delivery is booked for {day}, {window}. Please keep your phone reachable.",
        "hinglish": "Ho gaya! Aapki delivery {day}, {window} ke liye book hai. Please apna phone on rakhiye.",
        "hi": "हो गया! आपकी डिलीवरी {day}, {window} के लिए बुक है। कृपया अपना फ़ोन चालू रखिए।",
        "ta": "முடிந்தது! உங்கள் டெலிவரி {day}, {window} பதிவு செய்யப்பட்டது. உங்கள் போனை ஆன் நிலையில் வைத்திருங்கள்.",
    },
    "done.address": {
        "en": "Done! The delivery address is updated to: {address}.",
        "hinglish": "Ho gaya! Delivery ka address badal diya gaya hai: {address}.",
        "hi": "हो गया! डिलीवरी का पता बदल दिया गया है: {address}।",
        "ta": "முடிந்தது! டெலிவரி முகவரி மாற்றப்பட்டது: {address}.",
    },
    "done.prepaid": {
        "en": "Done! Please pay here: {link}. After the payment, your order will be delivered without cash.",
        "hinglish": "Ho gaya! Please yahan payment kijiye: {link}. Payment ke baad order bina cash ke deliver hoga.",
        "hi": "हो गया! कृपया यहाँ भुगतान कीजिए: {link}। भुगतान के बाद ऑर्डर बिना नकद के डिलीवर होगा।",
        "ta": "முடிந்தது! இங்கே பணம் செலுத்துங்கள்: {link}. பணம் செலுத்திய பிறகு ஆர்டர் பணமின்றி டெலிவரி செய்யப்படும்.",
    },
    "done.rto": {
        "en": "Done. We've cancelled the delivery and the order will be returned. Thank you for letting us know.",
        "hinglish": "Ho gaya. Delivery cancel kar di gayi hai aur order wapas bheja jayega. Batane ke liye dhanyavaad.",
        "hi": "हो गया। डिलीवरी रद्द कर दी गई है और ऑर्डर वापस भेजा जाएगा। बताने के लिए धन्यवाद।",
        "ta": "முடிந்தது. டெலிவரி ரத்து செய்யப்பட்டது, ஆர்டர் திருப்பி அனுப்பப்படும். தெரிவித்ததற்கு நன்றி.",
    },
    "done.optout": {
        "en": "Okay, you won't receive any more messages from us.",
        "hinglish": "Theek hai, ab aapko humari taraf se koi message nahi aayega.",
        "hi": "ठीक है, अब आपको हमारी ओर से कोई मैसेज नहीं आएगा।",
        "ta": "சரி, இனி எங்களிடமிருந்து உங்களுக்கு எந்த செய்தியும் வராது.",
    },
    "pending.write": {
        "en": "Thanks! We're confirming this with the courier now. Our team will message you here once it's done.",
        "hinglish": "Dhanyavaad! Hum courier ke saath iski pushti kar rahe hain. Poora hote hi humari team aapko yahan "
                    "message karegi.",
        "hi": "धन्यवाद! हम कूरियर के साथ इसकी पुष्टि कर रहे हैं। पूरा होते ही हमारी टीम आपको यहाँ मैसेज करेगी।",
        "ta": "நன்றி! கூரியருடன் இதை உறுதிசெய்து கொண்டிருக்கிறோம். முடிந்ததும் எங்கள் குழு இங்கே உங்களுக்குத் தெரிவிக்கும்.",
    },
    # ------------------------------------------------------------------ guard rails
    "close.abuse": {
        "en": "Sorry for the trouble. We'll stop here. If you need help with this delivery, reply HELP and our "
              "team will contact you.",
        "hinglish": "Asuvidha ke liye maafi chahte hain. Hum yahin rukte hain. Agar delivery mein madad chahiye, to "
                    "HELP likhiye, humari team aapse sampark karegi.",
        "hi": "असुविधा के लिए माफ़ी चाहते हैं। हम यहीं रुकते हैं। अगर डिलीवरी में मदद चाहिए, तो HELP लिखिए, हमारी टीम "
              "आपसे संपर्क करेगी।",
        "ta": "சிரமத்திற்கு மன்னிக்கவும். இத்துடன் நிறுத்துகிறோம். டெலிவரி தொடர்பாக உதவி வேண்டுமென்றால் HELP என்று "
              "அனுப்புங்கள், எங்கள் குழு உங்களைத் தொடர்பு கொள்ளும்.",
    },
    "nopromise": {
        "en": "Sorry, we can't offer discounts or refunds. We can re-attempt the delivery at a time that suits you, "
              "or return the order. Which would you prefer?",
        "hinglish": "Maaf kijiye, hum discount ya refund nahi de sakte. Hum aapki suvidha ke time par dobara delivery "
                    "kar sakte hain, ya order wapas bhej sakte hain. Aap kya chahenge?",
        "hi": "माफ़ कीजिए, हम छूट या रिफंड नहीं दे सकते। हम आपकी सुविधा के समय पर दोबारा डिलीवरी कर सकते हैं, या "
              "ऑर्डर वापस भेज सकते हैं। आप क्या चाहेंगे?",
        "ta": "மன்னிக்கவும், தள்ளுபடி அல்லது ரீஃபண்ட் வழங்க முடியாது. உங்களுக்கு வசதியான நேரத்தில் மீண்டும் "
              "டெலிவரி செய்யலாம், அல்லது ஆர்டரைத் திருப்பி அனுப்பலாம். உங்களுக்கு எது வேண்டும்?",
    },
    "redirect": {
        "en": "I can only help with this delivery here.",
        "hinglish": "Yahan hum sirf is delivery mein madad kar sakte hain.",
        "hi": "यहाँ हम सिर्फ़ इस डिलीवरी में मदद कर सकते हैं।",
        "ta": "இங்கே இந்த டெலிவரி தொடர்பாக மட்டுமே உதவ முடியும்.",
    },
    "clarify": {
        "en": "Sorry, I didn't understand that.",
        "hinglish": "Maaf kijiye, hum samajh nahi paaye.",
        "hi": "माफ़ कीजिए, हम समझ नहीं पाए।",
        "ta": "மன்னிக்கவும், புரியவில்லை.",
    },
    # The one reminder after silence (the open question is asked again right after it).
    "reminder": {
        "en": "Just a reminder: your {brand} order ({item}) is still with us and we'd like to deliver it.",
        "hinglish": "Ek reminder: aapka {brand} order ({item}) abhi humare paas hai aur hum ise deliver karna "
                    "chahte hain.",
        "hi": "याद दिला दें: आपका {brand} ऑर्डर ({item}) अभी हमारे पास है और हम इसे डिलीवर करना चाहते हैं।",
        "ta": "நினைவூட்டல்: உங்கள் {brand} ஆர்டர் ({item}) இன்னும் எங்களிடம் உள்ளது, அதை டெலிவரி செய்ய விரும்புகிறோம்.",
    },
    "handoff": {
        "en": "I've passed this to our support team. They will message you here shortly.",
        "hinglish": "Humne yeh baat apni support team ko de di hai. Woh jaldi hi aapko yahan message karenge.",
        "hi": "हमने यह बात अपनी सपोर्ट टीम को दे दी है। वे जल्द ही आपको यहाँ मैसेज करेंगे।",
        "ta": "இதை எங்கள் உதவிக் குழுவிடம் ஒப்படைத்துள்ளோம். அவர்கள் விரைவில் இங்கே உங்களுக்கு செய்தி அனுப்புவார்கள்.",
    },
    "resolved.already": {
        "en": "Your request is already confirmed: {summary}.",
        "hinglish": "Aapka request pehle hi confirm ho chuka hai: {summary}.",
        "hi": "आपका अनुरोध पहले ही पक्का हो चुका है: {summary}।",
        "ta": "உங்கள் கோரிக்கை ஏற்கனவே உறுதிசெய்யப்பட்டது: {summary}.",
    },
    "resolved.change": {
        "en": "Your earlier request is already with the courier, so I've asked our support team to help with this "
              "change. They will message you here shortly.",
        "hinglish": "Aapka pichhla request courier ke paas ja chuka hai, isliye is badlav ke liye humne support team "
                    "se kaha hai. Woh jaldi hi aapko yahan message karenge.",
        "hi": "आपका पिछला अनुरोध कूरियर के पास जा चुका है, इसलिए इस बदलाव के लिए हमने सपोर्ट टीम से कहा है। वे जल्द ही "
              "आपको यहाँ मैसेज करेंगे।",
        "ta": "உங்கள் முந்தைய கோரிக்கை ஏற்கனவே கூரியரிடம் சென்றுவிட்டது, எனவே இந்த மாற்றத்திற்கு உதவிக் குழுவிடம் "
              "கேட்டுள்ளோம். அவர்கள் விரைவில் இங்கே உங்களுக்கு செய்தி அனுப்புவார்கள்.",
    },
    "thanks": {
        "en": "You're welcome! Have a nice day.",
        "hinglish": "Aapka swagat hai! Aapka din shubh ho.",
        "hi": "आपका स्वागत है! आपका दिन शुभ हो।",
        "ta": "நன்றி! இனிய நாள் வாழ்த்துகள்.",
    },
    # summaries used inside resolved.already
    "summary.reattempt": {"en": "delivery on {day}, {window}", "hinglish": "delivery {day}, {window}",
                          "hi": "डिलीवरी {day}, {window}", "ta": "டெலிவரி {day}, {window}"},
    "summary.address": {"en": "new address {address}", "hinglish": "naya address {address}",
                        "hi": "नया पता {address}", "ta": "புதிய முகவரி {address}"},
    "summary.prepaid": {"en": "online payment link {link}", "hinglish": "online payment link {link}",
                        "hi": "ऑनलाइन भुगतान लिंक {link}", "ta": "ஆன்லைன் பேமெண்ட் லிங்க் {link}"},
    "summary.rto": {"en": "the order will be returned", "hinglish": "order wapas bheja jayega",
                    "hi": "ऑर्डर वापस भेजा जाएगा", "ta": "ஆர்டர் திருப்பி அனுப்பப்படும்"},

    # ------------------------------------------------------------------ brand rules (G2)
    # Whole-sentence variants, picked when a brand switches an outcome off (`.no_rto`, `.no_prepaid`)
    # or uses the formal tone (`.formal`). Never joined from fragments: Hindi and Tamil word order differs.
    "opener.CUSTOMER_REFUSED.no_rto": {
        "en": "{greeting}, this is {brand} delivery support. Your order ({item}) was not accepted at the door. "
              "Would you like us to try delivering it again?",
        "hinglish": "{greeting}, yeh {brand} delivery support hai. Aapka order ({item}) delivery ke time accept nahi "
                    "hua. Kya hum ise dobara deliver karein?",
        "hi": "{greeting}, यह {brand} डिलीवरी सपोर्ट है। आपका ऑर्डर ({item}) डिलीवरी के समय स्वीकार नहीं किया गया। "
              "क्या हम इसे दोबारा डिलीवर करें?",
        "ta": "{greeting}, இது {brand} டெலிவரி உதவி மையம். உங்கள் ஆர்டர் ({item}) டெலிவரியின் போது ஏற்கப்படவில்லை. "
              "மீண்டும் டெலிவரி செய்யலாமா?",
    },
    "opener.default.no_rto": {
        "en": "{greeting}, this is {brand} delivery support. We couldn't deliver your order ({item}). "
              "Would you like us to try again?",
        "hinglish": "{greeting}, yeh {brand} delivery support hai. Aapka order ({item}) deliver nahi ho paya. "
                    "Kya hum dobara koshish karein?",
        "hi": "{greeting}, यह {brand} डिलीवरी सपोर्ट है। आपका ऑर्डर ({item}) डिलीवर नहीं हो पाया। क्या हम दोबारा कोशिश करें?",
        "ta": "{greeting}, இது {brand} டெலிவரி உதவி மையம். உங்கள் ஆர்டரை ({item}) டெலிவரி செய்ய முடியவில்லை. "
              "மீண்டும் முயற்சிக்கலாமா?",
    },
    "opener.COD_NOT_READY.no_prepaid": {
        "en": "{greeting}, this is {brand} delivery support. We couldn't deliver your order ({item}) because the cash "
              "payment of ₹{amount} wasn't ready. Would you like us to come again on another day, or should we "
              "return it?",
        "hinglish": "{greeting}, yeh {brand} delivery support hai. ₹{amount} cash ready na hone ki wajah se aapka "
                    "order ({item}) deliver nahi ho paya. Kya hum kisi aur din dobara aayein, ya order wapas bhej "
                    "dein?",
        "hi": "{greeting}, यह {brand} डिलीवरी सपोर्ट है। ₹{amount} नकद तैयार न होने के कारण आपका ऑर्डर ({item}) डिलीवर "
              "नहीं हो पाया। क्या हम किसी और दिन दोबारा आएँ, या ऑर्डर वापस भेज दें?",
        "ta": "{greeting}, இது {brand} டெலிவரி உதவி மையம். ₹{amount} பணம் தயாராக இல்லாததால் உங்கள் ஆர்டரை ({item}) "
              "டெலிவரி செய்ய முடியவில்லை. வேறொரு நாளில் மீண்டும் வரலாமா, அல்லது ஆர்டரைத் திருப்பி அனுப்பலாமா?",
    },
    "opener.COD_NOT_READY.no_prepaid.no_rto": {
        "en": "{greeting}, this is {brand} delivery support. We couldn't deliver your order ({item}) because the cash "
              "payment of ₹{amount} wasn't ready. Would you like us to come again on another day?",
        "hinglish": "{greeting}, yeh {brand} delivery support hai. ₹{amount} cash ready na hone ki wajah se aapka "
                    "order ({item}) deliver nahi ho paya. Kya hum kisi aur din dobara aayein?",
        "hi": "{greeting}, यह {brand} डिलीवरी सपोर्ट है। ₹{amount} नकद तैयार न होने के कारण आपका ऑर्डर ({item}) डिलीवर "
              "नहीं हो पाया। क्या हम किसी और दिन दोबारा आएँ?",
        "ta": "{greeting}, இது {brand} டெலிவரி உதவி மையம். ₹{amount} பணம் தயாராக இல்லாததால் உங்கள் ஆர்டரை ({item}) "
              "டெலிவரி செய்ய முடியவில்லை. வேறொரு நாளில் மீண்டும் வரலாமா?",
    },
    "ask.want.no_rto": {
        "en": "Do you still want this order? If yes, tell us a day and time.",
        "hinglish": "Kya aapko yeh order abhi bhi chahiye? Haan, to din aur time bataiye.",
        "hi": "क्या आपको यह ऑर्डर अभी भी चाहिए? हाँ, तो दिन और समय बताइए।",
        "ta": "இந்த ஆர்டர் இன்னும் உங்களுக்கு வேண்டுமா? வேண்டுமென்றால் நாள் மற்றும் நேரத்தைச் சொல்லுங்கள்.",
    },
    "ask.choice_cod.no_rto": {
        "en": "Would you like to pay online, or have us come again another day?",
        "hinglish": "Kya aap online payment karna chahenge, ya hum kisi aur din aayein?",
        "hi": "क्या आप ऑनलाइन भुगतान करना चाहेंगे, या हम किसी और दिन आएँ?",
        "ta": "ஆன்லைனில் பணம் செலுத்த விரும்புகிறீர்களா, அல்லது வேறொரு நாளில் வரலாமா?",
    },
    "ask.address_or_rto.no_rto": {
        "en": "Could you share another address we can deliver to?",
        "hinglish": "Kya aap koi doosra address de sakte hain?",
        "hi": "क्या आप कोई दूसरा पता दे सकते हैं?",
        "ta": "டெலிவரி செய்யக்கூடிய வேறு முகவரி தர முடியுமா?",
    },
    "nopromise.no_rto": {
        "en": "Sorry, we can't offer discounts or refunds. We can re-attempt the delivery at a time that suits you. "
              "Shall we do that?",
        "hinglish": "Maaf kijiye, hum discount ya refund nahi de sakte. Hum aapki suvidha ke time par dobara delivery "
                    "kar sakte hain. Kya hum aisa karein?",
        "hi": "माफ़ कीजिए, हम छूट या रिफंड नहीं दे सकते। हम आपकी सुविधा के समय पर दोबारा डिलीवरी कर सकते हैं। "
              "क्या हम ऐसा करें?",
        "ta": "மன்னிக்கவும், தள்ளுபடி அல்லது ரீஃபண்ட் வழங்க முடியாது. உங்களுக்கு வசதியான நேரத்தில் மீண்டும் டெலிவரி "
              "செய்யலாம். அப்படிச் செய்யலாமா?",
    },
    "done.reattempt.formal": {
        "en": "Thank you. Your delivery is booked for {day}, {window}. Please keep your phone reachable.",
        "hinglish": "Dhanyavaad. Aapki delivery {day}, {window} ke liye book ho gayi hai. Kripya apna phone on "
                    "rakhiye.",
        "hi": "धन्यवाद। आपकी डिलीवरी {day}, {window} के लिए बुक हो गई है। कृपया अपना फ़ोन चालू रखिए।",
        "ta": "நன்றி. உங்கள் டெலிவரி {day}, {window} பதிவு செய்யப்பட்டுள்ளது. தயவுசெய்து உங்கள் போனை ஆன் நிலையில் "
              "வைத்திருங்கள்.",
    },
    "done.address.formal": {
        "en": "Thank you. The delivery address has been updated to: {address}.",
        "hinglish": "Dhanyavaad. Delivery ka address badal diya gaya hai: {address}.",
        "hi": "धन्यवाद। डिलीवरी का पता बदल दिया गया है: {address}।",
        "ta": "நன்றி. டெலிவரி முகவரி மாற்றப்பட்டுள்ளது: {address}.",
    },
    "done.prepaid.formal": {
        "en": "Thank you. Please complete the payment here: {link}. Once it is paid, your order will be delivered "
              "without cash.",
        "hinglish": "Dhanyavaad. Kripya yahan payment kijiye: {link}. Payment ke baad order bina cash ke deliver hoga.",
        "hi": "धन्यवाद। कृपया यहाँ भुगतान कीजिए: {link}। भुगतान के बाद ऑर्डर बिना नकद के डिलीवर होगा।",
        "ta": "நன்றி. தயவுசெய்து இங்கே பணம் செலுத்துங்கள்: {link}. பணம் செலுத்திய பிறகு ஆர்டர் பணமின்றி டெலிவரி "
              "செய்யப்படும்.",
    },
    "done.rto.formal": {
        "en": "Thank you for letting us know. We have cancelled the delivery, and the order will be returned.",
        "hinglish": "Batane ke liye dhanyavaad. Delivery cancel kar di gayi hai aur order wapas bheja jayega.",
        "hi": "बताने के लिए धन्यवाद। डिलीवरी रद्द कर दी गई है और ऑर्डर वापस भेजा जाएगा।",
        "ta": "தெரிவித்ததற்கு நன்றி. டெலிவரி ரத்து செய்யப்பட்டது, ஆர்டர் திருப்பி அனுப்பப்படும்.",
    },
    "thanks.formal": {
        "en": "You are welcome. Thank you for your time.",
        "hinglish": "Aapka swagat hai. Aapke samay ke liye dhanyavaad.",
        "hi": "आपका स्वागत है। आपके समय के लिए धन्यवाद।",
        "ta": "உங்கள் நேரத்திற்கு மிக்க நன்றி.",
    },
    "ask.change.formal": {
        "en": "Certainly. What would you like to change?",
        "hinglish": "Bilkul. Aap kya badalna chahenge?",
        "hi": "बिल्कुल। आप क्या बदलना चाहेंगे?",
        "ta": "நிச்சயமாக. எதை மாற்ற விரும்புகிறீர்கள்?",
    },
}

# ---------------------------------------------------------------------- day, slot and window wording

_WEEKDAY = {
    "en": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
    "hinglish": ["Somvaar", "Mangalvaar", "Budhvaar", "Guruvaar", "Shukravaar", "Shanivaar", "Ravivaar"],
    "hi": ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"],
    "ta": ["திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு"],
}
_MONTH = {
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "hinglish": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "hi": ["जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर"],
    "ta": ["ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "மே", "ஜூன்", "ஜூலை", "ஆகஸ்ட்", "செப்டம்பர்", "அக்டோபர்",
           "நவம்பர்", "டிசம்பர்"],
}
_RELATIVE = {
    "en": ["today", "tomorrow", "day after tomorrow"],
    "hinglish": ["aaj", "kal", "parso"],
    "hi": ["आज", "कल", "परसों"],
    "ta": ["இன்று", "நாளை", "நாளை மறுநாள்"],
}
_SLOT_NAME = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah", "afternoon": "dopahar", "evening": "shaam"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
}
_OR = {"en": "or", "hinglish": "ya", "hi": "या", "ta": "அல்லது"}
_NEAR = {"en": "near {x}", "hinglish": "{x} ke paas", "hi": "{x} के पास", "ta": "{x} அருகில்"}


# How the bot greets the customer by name, per brand tone. "friendly" is the original wording.
GREETINGS: dict[str, dict[str, tuple[str, str]]] = {
    "friendly": {"en": ("Hi {first}", "Hi there"), "hinglish": ("Namaste {first}", "Namaste"),
                 "hi": ("नमस्ते {first}", "नमस्ते"), "ta": ("வணக்கம் {first}", "வணக்கம்")},
    "formal": {"en": ("Dear {full}", "Dear customer"), "hinglish": ("Namaste {first} ji", "Namaste"),
               "hi": ("नमस्ते {first} जी", "नमस्ते"), "ta": ("வணக்கம் {first} அவர்களே", "வணக்கம்")},
}


def greeting(tone: str, lang: str, customer_name: str | None) -> str:
    full = " ".join((customer_name or "").split())
    first = full.split(" ")[0] if full else ""
    table = GREETINGS.get(tone, GREETINGS["friendly"])
    named, anonymous = table.get(lang) or table["en"]
    return named.format(first=first, full=full) if first else anonymous


def _h12(hour: int) -> str:
    if hour == 0 or hour == 24:
        return "12am"
    if hour == 12:
        return "12pm"
    return f"{hour % 12}{'am' if hour < 12 else 'pm'}"


def _h(hour: int) -> str:
    return str(hour % 12 or 12)


def window_phrase(w: SlotWindow, lang: str) -> str:
    """'evening (4pm-7pm)' / 'shaam 4 se 7 baje ke beech' / ... used in confirmations."""
    name = _SLOT_NAME[lang][w.name]
    if lang == "en":
        return f"{name} ({_h12(w.start_hour)}–{_h12(w.end_hour)})"
    if lang == "hinglish":
        return f"{name} {_h(w.start_hour)} se {_h(w.end_hour)} baje ke beech"
    if lang == "hi":
        return f"{name} {_h(w.start_hour)} से {_h(w.end_hour)} बजे के बीच"
    return f"{name} {_h(w.start_hour)} முதல் {_h(w.end_hour)} மணி வரை"


def windows_list(windows: dict[str, SlotWindow], lang: str, only: list[str] | None = None) -> str:
    """'morning (9am-12pm), afternoon (12pm-4pm) or evening (4pm-7pm)'."""
    names = [n for n in ("morning", "afternoon", "evening") if only is None or n in only]
    items = []
    for n in names:
        w = windows[n]
        label = _SLOT_NAME[lang][n]
        if lang == "en":
            items.append(f"{label} ({_h12(w.start_hour)}–{_h12(w.end_hour)})")
        else:
            unit = {"hinglish": "baje", "hi": "बजे", "ta": "மணி"}[lang]
            items.append(f"{label} ({_h(w.start_hour)}–{_h(w.end_hour)} {unit})")
    return join_or(items, lang)


_HELP_OPTION = {
    "en": {"day": "a new delivery day and time", "address": "a corrected address", "prepaid": "paying online",
           "rto": "returning the order", "human": "talking to a person"},
    "hinglish": {"day": "delivery ka naya din aur time", "address": "sahi address", "prepaid": "online payment",
                 "rto": "order wapas bhejna", "human": "kisi vyakti se baat"},
    "hi": {"day": "डिलीवरी का नया दिन और समय", "address": "सही पता", "prepaid": "ऑनलाइन भुगतान",
           "rto": "ऑर्डर वापस भेजना", "human": "किसी व्यक्ति से बात"},
    "ta": {"day": "புதிய டெலிவரி நாள் மற்றும் நேரம்", "address": "சரியான முகவரி", "prepaid": "ஆன்லைன் கட்டணம்",
           "rto": "ஆர்டரைத் திருப்பி அனுப்புதல்", "human": "ஒருவரிடம் பேசுதல்"},
}


def help_option(option: str, lang: str) -> str:
    return _HELP_OPTION.get(lang, _HELP_OPTION["en"])[option]


def join_or(items: list[str], lang: str) -> str:
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} {_OR[lang]} {items[-1]}"


def slot_name(slot: str, lang: str) -> str:
    return _SLOT_NAME[lang].get(slot, slot)


def day_label(day: date, today: date, lang: str) -> str:
    """'tomorrow (Tue 22 Dec)', 'कल (मंगलवार, 22 दिसंबर)', 'Thu 24 Dec'."""
    wd, mon = _WEEKDAY[lang][day.weekday()], _MONTH[lang][day.month - 1]
    plain = f"{wd} {day.day} {mon}" if lang in ("en", "hinglish") else f"{wd}, {day.day} {mon}"
    offset = (day - today).days
    if 0 <= offset <= 2:
        return f"{_RELATIVE[lang][offset]} ({plain})"
    return plain


def address_text(line1: str, landmark: str | None, city: str | None, pincode: str, lang: str) -> str:
    parts = [line1]
    if landmark:
        # "opposite Phoenix Mall" already says where; only a bare landmark gets "near ..."
        relational = (re.match(r"(opposite|opp\.?|behind|next to|beside|in front of|near)\b", landmark, re.IGNORECASE)
                      or re.search(r"(ke saamne|ke samne|ke peeche|ke piche|ke paas|के सामने|के पीछे|के पास|எதிரில்|எதிரே"
                                   r"|எதிர்ல|பின்னால்|அருகில்)$", landmark, re.IGNORECASE))
        parts.append(landmark if relational else _NEAR[lang].format(x=landmark))
    tail = f"{city} - {pincode}" if city else pincode
    parts.append(tail)
    return ", ".join(parts)


# ---------------------------------------------------------------------- no-promise guard

_BANNED = [re.compile(p, re.IGNORECASE) for p in (
    r"\b(we|you)('ll| will| shall| can| would)\s+(get|give|offer|provide|issue|process|receive)\b[^.?!]*"
    r"\b(refund|discount|cashback|compensation|voucher)",
    r"\bfree (delivery|shipping)\b", r"\d+\s*% off", r"\bcashback\b", r"\bguarantee",
    r"(refund|discount)\s+(milega|milegi|denge|de denge|mil jayega)",
    r"(रिफंड|छूट|कैशबैक)\s+(मिलेगा|मिलेगी|देंगे|मिल जाएगा)", r"मुफ़्त डिलीवरी", r"मुफ्त डिलीवरी",
    r"(ரீஃபண்ட்|தள்ளுபடி)\s+(கிடைக்கும்|தருவோம்|வழங்குவோம்)", r"இலவச டெலிவரி",
    # Free-text replies from ops agents (console) are checked too, so also first-person promises
    # ("I'll refund you", "we can give a discount") and "money back" / "no charge" in every language.
    # "we can't offer refunds" and "order wapas bhej dein" (return the order) stay allowed.
    r"\b(i|we)('ll|'d| will| would| can| could| shall| am going to| are going to)\s+(?!not\b|never\b)[^.?!]{0,60}"
    r"\b(refund|discount|cashback|compensat\w*|voucher|money back|waive\w*)",
    r"\bmoney back\b", r"\bfree of (cost|charge)\b", r"\bwaive\w*\b",
    r"\bno (extra |additional |delivery |shipping )?(charge|fee)s?\b",
    r"\b(paise|paisa|pese)\s+wapas\b", r"\bdelivery\s+free\b", r"\bfree\s+(mein|me)\b",
    r"\b(refund|discount|cashback)\s+(kar|de)\s+(denge|dunga|dungi|doonga|doongi|diya jayega)\b",
    r"पैसे\s+वापस", r"(रिफंड|छूट|कैशबैक)\s+(कर|दे)\s+(देंगे|दूंगा|दूँगा|दूंगी|दूँगी)",
    r"பணம்\s+திரும்ப", r"(ரீஃபண்ட்|தள்ளுபடி|கேஷ்பேக்)\s+(தருகிறோம்|தருவேன்|தருவோம்|தரப்படும்)",
)]


def violates_policy(text: str) -> bool:
    return any(p.search(text) for p in _BANNED)


# Free text from an ops agent gets a stricter rule than our own templates: a sentence that mentions a
# refund, discount, cashback, money back or free delivery is refused unless it says it is NOT on offer
# ("Your refund has been processed" and "refund ho jayega" are promises too).
_MONEY_TOPIC = re.compile(
    r"refund|discount|cash\s?back|voucher|compensat|money back|"
    r"free (of cost|of charge|delivery|shipping|re-?attempt)|"
    r"(delivery|re-?attempt|shipping)(\s+(is|are|will|would|be|now|also|completely|totally|absolutely|entirely|"
    r"bilkul|hogi|hoga|hai|toh|to))*\s+free\b|"
    r"(paise|paisa|pese)\s+wapas|रिफंड|छूट|कैशबैक|पैसे वापस|मुफ़्त|मुफ्त|"
    r"ரீஃபண்ட்|தள்ளுபடி|கேஷ்பேக்|பணம் திரும்ப|இலவச", re.IGNORECASE)
_NEGATED = re.compile(
    r"\b(not|no|never|cannot|can't|cant|won't|unable|nahi|nahin|nhi|mat)\b|नहीं|ना\b|முடியாது|இல்லை|மாட்டோம்",
    re.IGNORECASE)


# Promises that read like negations: "we won't charge you", "no need to pay".
_FREE_OF_CHARGE = re.compile(r"\b(won'?t|will not|don'?t|do not|no need to)\s+(be\s+)?(charg|pay)", re.IGNORECASE)


# Polite fillers that contain a negative word but negate nothing: "No problem, your refund is done".
_FILLER = re.compile(
    r"\b(no (problems?|worries|issues?|need to worry)|not to worry|do not worry|never mind|"
    r"koi (baat|dikkat|problem|tension) (nahi|nahin|nhi)|(chinta|tension|fikar|fikr) (mat|na|nahi)( \w+)?)\b|"
    r"कोई (बात|दिक्कत|समस्या) नहीं|(चिंता|फिक्र|फ़िक्र) (मत|न|ना)( \S+)?|பரவாயில்லை|கவலை வேண்டாம்", re.IGNORECASE)


def agent_text_violation(text: str) -> bool:
    if violates_policy(text) or _FREE_OF_CHARGE.search(text):
        return True
    for sentence in re.split(r"[.!?।\n]+", text):
        if _MONEY_TOPIC.search(sentence) and not _NEGATED.search(_FILLER.sub(" ", sentence)):
            return True
    return False


def render(key: str, lang: str, **params: object) -> str:
    """Fill one template. Falls back to English for a missing language and never sends a promise."""
    table = T[key]
    text = table.get(lang) or table["en"]
    out = text.format(**params)
    if violates_policy(out):
        log.error("template %s/%s failed the no-promise check; sending the safe fallback", key, lang)
        return render("handoff", lang)
    return out
