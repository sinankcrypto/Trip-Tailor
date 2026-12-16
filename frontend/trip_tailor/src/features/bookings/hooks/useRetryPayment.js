import { useState } from "react";
import toast from "react-hot-toast";
import { retryPayment } from "../services/BookingService";

export const useRetryPayment = () => {
  const [retryingId, setRetryingId] = useState(null);

  const handleRetryPayment = async (bookingId) => {
    setRetryingId(bookingId);
    try {
      const data = await retryPayment(bookingId);
      if (data?.checkout_url) {
        window.location.href = data.checkout_url;
        return data;
      }
      toast.error("Unable to initiate payment checkout");
    } catch (err) {
      const message =
        err.response?.data?.error ||
        err.response?.data?.detail ||
        err.message ||
        "Failed to retry payment";
      toast.error(message);
    } finally {
      setRetryingId(null);
    }
  };

  return { handleRetryPayment, retryingId };
};
